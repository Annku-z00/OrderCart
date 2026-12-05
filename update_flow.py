"""
update_flow.py
==============

The permission-gated, fully automatic release-update flow.

A startup check only *announces* an update.  Nothing is downloaded into the
install and nothing is replaced until the customer clicks **Restart &
Install**, which grants permission for this one install.  From there the whole
chain is automatic: verified payload, graceful release of our own file locks,
optional UAC elevation for a read-only AppDir, detached PowerShell swap and
relaunch.

Every side effect is injectable, so the gate and the shutdown order can be
tested offline without touching the network, PowerShell or a real WhatsApp
session.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)


class UpdateFlow:
    """One permission decision plus a background check worker.

    ``checker`` is called on a daemon thread; its result is handed to
    ``on_result`` (the bridge push) and cached for ``ttl`` seconds.  The bridge
    itself never blocks on the network.
    """

    def __init__(
        self,
        *,
        checker: Callable[..., Dict[str, Any]],
        on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_state: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_progress: Optional[Callable[[int, int], None]] = None,
        log: Optional[logging.Logger] = None,
        now: Optional[Callable[[], float]] = None,
    ) -> None:
        self.checker = checker
        self.on_result = on_result or (lambda result: None)
        self.on_state = on_state or (lambda state: None)
        self.on_progress = on_progress or (lambda received, total: None)
        self.log = log or logger
        self._now = now or time.time
        self._granted = True  # the bridge call itself is the customer's click
        self._cache: Optional[Dict[str, Any]] = None
        self._checked_at = 0.0
        self._thread: Optional[threading.Thread] = None
        self._download_thread: Optional[threading.Thread] = None
        self._cancel = threading.Event()
        self._state: Dict[str, Any] = {
            "phase": "idle", "received": 0, "total": 0,
            "error": "", "staged": None, "version": "",
        }
        self._lock = threading.RLock()

    # -- permission -------------------------------------------------------
    def grant(self, reason: str = "ui") -> None:
        """Remember the customer's explicit consent for this install."""
        with self._lock:
            self._granted = True
        self.log.info("event=update_permission_granted reason=%s", reason)

    def deny(self, reason: str = "ui") -> None:
        with self._lock:
            self._granted = False
        self.log.info("event=update_permission_denied reason=%s", reason)

    @property
    def granted(self) -> bool:
        with self._lock:
            return self._granted

    def authorize(self, *, busy: bool = False) -> Dict[str, Any]:
        """The single gate both the click and the tests go through."""
        if not self.granted:
            return {
                "ok": False,
                "permission_required": True,
                "error": "Update permission was not granted.",
            }
        # Only an active OCR batch blocks: auto-reply and sockets are closed
        # gracefully below, they are not a reason to refuse the install.
        if busy:
            return {
                "ok": False,
                "error": "Stop the current run before updating.",
            }
        return {"ok": True}

    # -- background check -------------------------------------------------
    def check(
        self,
        *,
        manual: bool = False,
        enabled: bool = True,
        check_on_start: bool = True,
        context: Optional[Dict[str, Any]] = None,
        ttl: float = 3600.0,
    ) -> Dict[str, Any]:
        """Start (or reuse) a background check; return immediately."""
        if not enabled:
            return {"ok": False, "disabled": True}
        if not manual and not check_on_start:
            return {"ok": False, "skipped": True}
        now = self._now()
        with self._lock:
            if (
                not manual
                and self._cache is not None
                and (now - self._checked_at) < ttl
            ):
                return dict(self._cache)
            if self._thread is not None and self._thread.is_alive():
                return {"ok": True, "started": False, "checking": True}

            def worker() -> None:
                try:
                    result = self.checker(**(context or {}))
                except Exception as exc:  # never let a probe kill the thread
                    result = {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                with self._lock:
                    self._cache = result
                    self._checked_at = self._now()
                    self._thread = None
                self.on_result(result)

            self._thread = threading.Thread(
                target=worker, name="release-update-check", daemon=True
            )
            self._thread.start()
            return {"ok": True, "started": True, "checking": True}

    # -- explicit download state machine ----------------------------------
    def state(self) -> Dict[str, Any]:
        """A JSON-safe snapshot: phase is idle/downloading/verifying/ready/
        failed/cancelled."""
        with self._lock:
            return dict(self._state)

    def _set_phase(self, phase: str, **fields: Any) -> Dict[str, Any]:
        with self._lock:
            self._state.update(phase=phase, **fields)
            snapshot = dict(self._state)
        self.on_state(snapshot)
        return snapshot

    def progress(self, received: int, total: int) -> None:
        """Live download tick; reaching 100% flips to the verifying phase."""
        received, total = int(received or 0), int(total or 0)
        with self._lock:
            self._state.update(received=received, total=total)
            phase = self._state.get("phase")
        if total and received >= total and phase == "downloading":
            self._set_phase("verifying", received=received, total=total)
        self.on_progress(received, total)

    def start_download(
        self,
        info: Dict[str, Any],
        *,
        stager: Callable[..., Dict[str, Any]],
        root: str,
        busy: bool = False,
    ) -> Dict[str, Any]:
        """Start the verified download in the background — never on a check."""
        decision = self.authorize(busy=busy)
        if not decision["ok"]:
            return decision
        with self._lock:
            if self._download_thread is not None and self._download_thread.is_alive():
                return {
                    "ok": True, "started": False,
                    "phase": self._state.get("phase"),
                }
            self._cancel.clear()
            self._state.update(
                staged=None, error="", received=0, total=0,
                version=str(info.get("latest") or ""),
            )
        self._set_phase("downloading")

        def worker() -> None:
            try:
                staged = stager(info, root, progress=self.progress)
                if self._cancel.is_set():
                    self._discard(staged)
                    self._set_phase("cancelled", staged=None)
                    return
                if not staged.get("ok"):
                    self._set_phase(
                        "failed", staged=None,
                        error=str(staged.get("error") or "download failed"),
                    )
                    return
                self._set_phase("verifying")
                # Re-check the cancel INSIDE the lock that writes the final
                # phase: a cancel that lands between the check below and this
                # transition must still win, otherwise the worker would
                # overwrite "cancelled" with "ready" and leave an installable
                # staged payload for an update the user just cancelled.
                with self._lock:
                    cancelled = self._cancel.is_set()
                    if not cancelled:
                        self._state.update(
                            phase="ready", staged=staged,
                            received=int(staged.get("size") or 0),
                            total=int(staged.get("size") or 0),
                        )
                        snapshot = dict(self._state)
                if cancelled:
                    self._discard(staged)
                    self._set_phase("cancelled", staged=None)
                    return
                self.on_state(snapshot)
            except Exception as exc:  # never kill the worker thread
                # A cancel that landed while the stager was running wins: it
                # must never be rewritten as a failure by the same worker.
                with self._lock:
                    cancelled = (
                        self._cancel.is_set()
                        or self._state.get("phase") == "cancelled"
                    )
                if not cancelled:
                    self._set_phase(
                        "failed", staged=None,
                        error=f"{type(exc).__name__}: {exc}",
                    )

        self._download_thread = threading.Thread(
            target=worker, name="release-update-download", daemon=True
        )
        self._download_thread.start()
        return {"ok": True, "started": True, "phase": "downloading"}

    @staticmethod
    def _discard(staged: Optional[Dict[str, Any]]) -> None:
        folder = str((staged or {}).get("update_dir") or "")
        if folder:
            shutil.rmtree(folder, ignore_errors=True)

    def cancel(self) -> Dict[str, Any]:
        """Cancel a background download; safe to call when idle."""
        with self._lock:
            active = self._state.get("phase") in ("downloading", "verifying", "checking")
            staged = self._state.get("staged")
            self._cancel.set()
        if not active:
            return {"ok": False, "error": "no download is in progress"}
        self._discard(staged)
        self._set_phase("cancelled", staged=None, error="")
        self.log.info("event=release_update_download_cancelled")
        return {"ok": True, "phase": "cancelled"}

    def staged_download(self) -> Optional[Dict[str, Any]]:
        """Hand the verified payload to the installer exactly once."""
        with self._lock:
            staged = self._state.get("staged")
            self._state["staged"] = None
        return staged

    def clear_download(self) -> None:
        with self._lock:
            self._cancel.set()
            staged = self._state.get("staged")
        self._discard(staged)
        self._set_phase("idle", staged=None, error="", received=0, total=0)

    # -- lock release -----------------------------------------------------
    def graceful_shutdown(
        self,
        *,
        stop_auto_reply: Optional[Callable[[], Any]] = None,
        stop_sessions: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        """Release our own file locks before the detached swap starts.

        Each step is best-effort: a bot/listener failure is logged but must
        never leave a half-updated install.  An active OCR batch is blocked by
        :meth:`authorize`, not by stopping it mid-write.
        """
        done = {"auto_reply": False, "sessions": False}
        if stop_auto_reply is not None:
            try:
                stop_auto_reply()
                done["auto_reply"] = True
            except Exception as exc:  # pragma: no cover - defensive
                self.log.warning("event=update_shutdown_auto_reply_failed error=%s", exc)
        if stop_sessions is not None:
            try:
                stop_sessions()
                done["sessions"] = True
            except Exception as exc:  # pragma: no cover - defensive
                self.log.warning("event=update_shutdown_sessions_failed error=%s", exc)
        self.log.info(
            "event=update_shutdown auto_reply=%s sessions=%s",
            done["auto_reply"], done["sessions"],
        )
        return done
