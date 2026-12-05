"""
client_guard/monitor.py
=======================

The 30-minute re-check that keeps a running app honest.

A licence is checked when the app starts, which is exactly what a customer who
never closes the app avoids: leave OrderCart open for a month and a revocation
published on day two would never arrive.  :class:`GuardMonitor` closes that hole
with one daemon thread that re-verifies every ``CHECK_INTERVAL_SECONDS`` and
reports through ``on_change`` when the answer *changes* - so the app shows one
toast, not one every half hour.

Rules the thread follows
------------------------
* **Daemon, and one only.**  ``start()`` is idempotent, the thread never holds
  the process open, and ``stop()`` joins it in well under a second (the thread
  waits on an ``Event``, not on ``sleep``).
* **It never raises into the app.**  ``guard.status()`` already returns a dict
  for every failure; a crash inside the callback is logged and swallowed.
* **It never fights the worker.**  The verifier is re-entrant (``RLock``), and
  a network hiccup only downgrades the verdict to ``offline`` - which the
  verifier itself maps back to the last proven row.
* **The first tick is silent.**  The start-up check owns the "you are not
  licensed" screen; the monitor only reports *changes*.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, Optional

#: How often a running app re-asks the seller's ledger.
CHECK_INTERVAL_SECONDS = 30 * 60

#: Called with the fresh verdict whenever ``code`` changes.
ChangeCallback = Callable[[Dict[str, Any]], None]


class GuardMonitor:
    """Re-checks a :class:`client_guard.verifier.Guard` on a timer."""

    def __init__(
        self,
        guard: Any,
        *,
        on_change: Optional[ChangeCallback] = None,
        interval: float = CHECK_INTERVAL_SECONDS,
        logger: Any = None,
        integrity_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.guard = guard
        self.on_change = on_change
        self.interval = max(1.0, float(interval))
        self.logger = logger
        # Layer 4: optional per-tick integrity probe.  Returns truthy when a
        # pinned asset changed under the running app; the failure then rides
        # the SAME licence verdict channel (never a raw path or diagnostic in
        # the log).  ``None`` keeps the licence-only behaviour (tests, source).
        self.integrity_fn = integrity_fn
        self._tamper_flagged = False
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_code = ""
        self.last_verdict: Dict[str, Any] = {}
        self.checks = 0

    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive() and not self._stop.is_set())

    def start(self) -> bool:
        """Start the timer thread (``False`` when it was already running)."""
        with self._lock:
            if self.running:
                return False
            self._stop.clear()
            thread = threading.Thread(
                target=self._run, name="msguard-monitor", daemon=True
            )
            self._thread = thread
            thread.start()
            return True

    def stop(self, timeout: float = 2.0) -> None:
        """Ask the thread to finish and wait briefly for it."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout)))
        self._thread = None

    # ------------------------------------------------------------------
    def check_now(self) -> Dict[str, Any]:
        """One synchronous re-check (the *Refresh licence* button uses this)."""
        # Layer 4: probe integrity first.  A tampered install must fail the
        # licence verdict itself - the app treats this exactly like a refusal.
        if self.integrity_fn is not None:
            try:
                tampered = bool(self.integrity_fn())
            except Exception:  # noqa: BLE001 - a probe crash is not tampering
                tampered = False
            if tampered and not self._tamper_flagged:
                self._tamper_flagged = True
                self._log("warning", "licence: integrity probe failed - refusing")
                verdict = {
                    "licensed": False,
                    "unlocked": False,
                    "code": "tampered",
                    "reason": "the installation failed its integrity check",
                }
                self.last_verdict = verdict
                self._notify(verdict)
                return verdict
            if not tampered:
                self._tamper_flagged = False
        try:
            verdict = self.guard.status(check_online=True)
        except Exception as exc:
            self._log("warning", "licence monitor: check failed: %s", exc)
            return dict(self.last_verdict)
        if not isinstance(verdict, dict):
            return dict(self.last_verdict)
        self.checks += 1
        previous = self._last_code
        self._last_code = str(verdict.get("code") or "")
        self.last_verdict = verdict
        if previous and previous != self._last_code:
            self._log(
                "info",
                "licence changed: %s -> %s (%s)",
                previous,
                self._last_code,
                verdict.get("reason") or "no detail",
            )
            self._notify(verdict)
        return verdict

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._stop.wait(self.interval):
                return
            try:
                self.check_now()
            except Exception as exc:  # the thread must outlive any mistake
                self._log("warning", "licence monitor: tick failed: %s", exc)

    def _notify(self, verdict: Dict[str, Any]) -> None:
        callback = self.on_change
        if callback is None:
            return
        try:
            callback(verdict)
        except Exception as exc:
            self._log("warning", "licence monitor: callback failed: %s", exc)

    def _log(self, level: str, message: str, *args: Any) -> None:
        if self.logger is None:
            return
        try:
            writer = getattr(self.logger, level, None) or self.logger.info
            writer(message, *args)
        except Exception:
            pass
