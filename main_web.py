"""
main_web.py
===========

OrderCart desktop GUI (PyWebview + HTML/CSS/JS "matte dark" dashboard).

Replaces the tkinter window in ``main_tk.py`` with a modern webview shell:

* ``webview.create_window`` loads ``ui/index.html`` (matte-dark + pastel UI).
* :class:`Api` is exposed to JavaScript as ``window.pywebview.api``.
* Pressing RUN in the UI calls :meth:`Api.start_extraction`, which spawns the
  orchestrator in a background thread so the window never freezes.
* Every log line / progress tick is pushed back into the UI with
  ``window.evaluate_js('appendLog(...)')`` / ``updateStats(...)`` /
  ``updateProgress(...)``.

Design notes (mirrors main_tk.py)
---------------------------------
* Heavy imports (the WhatsApp client, OCR stack, label PDF generator) happen
  *inside* the worker thread / export handler on first use, so the window opens
  instantly.  The Excel export needs no third-party wheel at all (it writes the
  workbook with `zipfile`).  `core.control.RunControl` is imported directly —
  importing `core.orchestrator` here would drag in `requests` at start-up.
* Log messages are JSON-encoded into the ``evaluate_js`` snippet so quotes,
  newlines and currency symbols cannot break the JavaScript string literal.
* Disable the RunControl directly exposes Pause / Stop to the UI.

Run from source::

    py -3.12 main_web.py
"""

from __future__ import annotations

import base64
import copy
import csv
import json
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import webview

import app_paths
import integrity
from core.control import RunControl
from core.term_progress import TerminalPacman
from frameflow_config import (
    atomic_write_config,
    config_file_error,
    dump_round_trip,
    ensure_dirs,
    load_config,
    load_round_trip,
    validate_config,
)
from licence import LICENCE_LEDGER_URL, LICENCE_PUBLIC_KEY, licence_summary
from licence.verifier import LicenceVerifier
from client_guard import pubkey as guard_pubkey
from client_guard.monitor import GuardMonitor
from client_guard.verifier import OFFLINE_GRACE_DAYS, Guard
from output.corrections import apply_corrections
from output.writer import collapse_duplicate_crops, master_list_value
from updater import (
    UPDATE_REPO,
    app_dir_writable,
    app_version,
    is_newer,
    apply_update as apply_git_update,
    check_for_update,
    check_release_update,
    cleanup_stale_update,
    launch_apply_script,
    releases_url,
    stage_update,
    terminate_process,
    wait_for_apply_script,
)
# Task 1.4: the single install lock both the manual Install button and the
# opt-in auto-install worker take, so two swap scripts never run at once.
from updater import _INSTALL_LOCK

APP_TITLE = "OrderCart — WhatsApp Order Extractor"

#: Value of the date-filter option meaning "every date at once".  The Notepad
#: export then writes one positional list for the whole file (line N = chat N).
ALL_DATES = "__all__"

#: The one sentence the lock screen prints when the seller's list has refused
#: this PC for good (revoked, deleted, expired).  Stated in the customer's own
#: words on purpose: the verdict codes are for the log, not for the screen.
_LOCK_REASON = "This license has been revoked or expired."

#: The verdicts :data:`_LOCK_REASON` covers.  ``wrong_device`` / ``offline`` /
#: ``clock_rollback`` keep their own, more useful messages.
_LOCK_CODES = frozenset({"revoked", "expired", "not_listed", "not_active"})

#: The tail of a masked secret: ``••••••••1234``.  The bullet is the marker a
#: settings payload uses to say "this is not the real value" - :func:`_looks_masked`
#: relies on it, so it must never appear in a real WAHA key.
_MASK_CHAR = "\u2022"


def _mask_api_key(value: Any) -> str:
    """Return a display-safe form of an API key (never the plaintext).

    The webview is a browser context: anything pushed into the DOM can be read
    from devtools, an extension or an injected script.  The seller only needs
    to *recognise* the key, so only the last four characters survive::

        "ab0acbf620654eeb851f3f2bb8df1492" -> "••••••••1492"

    An empty key stays empty and a short one is masked completely.
    """
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 4:
        return _MASK_CHAR * 4
    return f"{_MASK_CHAR * 8}{text[-4:]}"


def _looks_masked(value: Any) -> bool:
    """True when ``value`` is a :func:`_mask_api_key` placeholder, not a key.

    Checks any of the mask-style bullet glyphs (``•▪●○◦·``): the page only
    ever displays the ``•`` hint, so a real key carrying any of these is a
    masked value (or a paste mistake) and must never overwrite ``config.yaml``.
    """
    text = str(value or "")
    return any(char in text for char in ("\u2022", "\u25aa", "\u25cf",
                                         "\u25cb", "\u25e6", "\u00b7"))


def _worker_count(value: Any, default: int) -> int:
    """Clamp a worker setting to a positive integer for the Settings view."""
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _bool_setting(value: Any, default: bool) -> bool:
    """Read a checkbox-style setting without trusting its type.

    The bridge can carry a JSON ``true``/``false``, the string ``"true"`` or
    ``"on"`` (an HTML form), or nothing at all.  Anything unrecognised keeps
    the configured default instead of silently flipping the feature.
    """
    if value is None or str(value).strip() == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _is_development_build() -> bool:
    """True only for a source checkout, never for a shipped build.

    A source checkout (``python main_web.py``, the pytest run) has no shipped
    licence payload, so a missing public key there is expected and must not
    brick the developer.  A **frozen** build is the shipped app: there, a
    missing / unreadable licence core is corruption and the gates fail closed.

    ``ORDERCART_RELEASE=1`` still forces release semantics from source (the
    tests use it to simulate a shipped build).  The old ``ORDERCART_DEV_MODE``
    escape hatch is deliberately gone: it was honoured inside a frozen build
    too, so a customer could set one environment variable and run the app
    without a licence.  Development mode is a property of the *binary*, not of
    the environment it is launched from.
    """
    if bool(getattr(sys, "frozen", False)):
        return False
    release = os.environ.get("ORDERCART_RELEASE", "").strip().lower()
    return release not in {"1", "true", "yes", "on"}


def _devtools_enabled() -> bool:
    """True only for an explicitly authorised **source** run.

    pywebview wires DevTools, the browser accelerator keys (F12 / Ctrl+Shift+I)
    and the right-click context menu to its ``debug`` flag, so this single
    answer is what keeps the shipped window free of every inspection surface.
    A frozen build always answers ``False`` - ``ORDERCART_DEV`` must never open
    DevTools inside a customer's copy.
    """
    if bool(getattr(sys, "frozen", False)):
        return False
    return os.environ.get("ORDERCART_DEV", "").strip().lower() in {
        "1", "true", "yes", "on",
    }



#: project root (works from source and from a PyInstaller --onedir build)
def _app_root() -> str:
    if getattr(sys, "frozen", False):  # PyInstaller
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


ROOT = _app_root()
APP_VERSION = app_version(ROOT)


def _ui_dir() -> str:
    """Locate the bundled ``ui/`` folder (PyInstaller unpacks extras in _MEIPASS)."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass and os.path.isdir(os.path.join(meipass, "ui")):
            return os.path.join(meipass, "ui")
        return os.path.join(ROOT, "ui")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")


def configure_logging(log_dir: str) -> logging.Logger:
    """Log to ``logs/ordercart.log`` (and console when running from source)."""
    os.makedirs(log_dir, exist_ok=True)
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    if not any(isinstance(h, logging.FileHandler) for h in logger.handlers):
        file_handler = logging.FileHandler(
            os.path.join(log_dir, "ordercart.log"), encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)

    if not getattr(sys, "frozen", False) and not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        for h in logger.handlers
    ):
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        logger.addHandler(stream)

    return logging.getLogger("ordercart")


# ---------------------------------------------------------------------------
# Status counters for the KPI cards
# ---------------------------------------------------------------------------
_SUCCESS_STATUSES = {
    "OK", "TRUNC", "FALLBACK_NAME", "FALLBACK_ADDRESS", "PARTIAL",
}
_FAILED_STATUSES = {
    "FAILED", "MISSING", "NO_IMAGE", "TRANSIENT_ERROR",
}


# ---------------------------------------------------------------------------
# Frameless window geometry (pure helpers, unit-tested)
# ---------------------------------------------------------------------------
#: Minimum *logical* window size the page is designed for.  The Win32 calls
#: below work in physical pixels, so ``Api`` scales these by the window's DPI
#: before clamping.
WINDOW_MIN_WIDTH = 960
WINDOW_MIN_HEIGHT = 640

#: The eight directions a frameless window can be resized from.
WINDOW_RESIZE_EDGES = (
    "left", "right", "top", "bottom",
    "topleft", "topright", "bottomleft", "bottomright",
)


def _maximize_rect(work_area: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    """Turn an ``rcWork`` box (left, top, right, bottom) into ``(x, y, w, h)``.

    A frameless window maximised through WinForms' ``WindowState`` covers the
    whole monitor, taskbar included.  Positioning it on the monitor's *work*
    area instead keeps the taskbar usable, exactly like a titled window.
    """
    left, top, right, bottom = (int(v) for v in work_area)
    return (left, top, max(1, right - left), max(1, bottom - top))


def _resize_rect(
    start_rect: Tuple[int, int, int, int],
    direction: str,
    dx: int,
    dy: int,
    min_width: int,
    min_height: int,
) -> Tuple[int, int, int, int]:
    """Apply a pointer delta to one edge/corner of *start_rect*.

    Dragging the left or top edge moves the origin *and* the size, while the
    opposite edge stays pinned.  A size below the minimum is clamped without
    letting that pinned edge drift: the moving edge stops at
    ``opposite - minimum``.
    """
    x, y, width, height = (int(v) for v in start_rect)
    direction = str(direction or "").strip().lower()

    if "left" in direction:
        x += dx
        width -= dx
    elif "right" in direction:
        width += dx

    if "top" in direction:
        y += dy
        height -= dy
    elif "bottom" in direction:
        height += dy

    min_width = max(1, int(min_width))
    min_height = max(1, int(min_height))
    if width < min_width:
        if "left" in direction:
            x += width - min_width    # pin the right edge
        width = min_width
    if height < min_height:
        if "top" in direction:
            y += height - min_height  # pin the bottom edge
        height = min_height

    return (int(x), int(y), int(width), int(height))


def _default_restore_rect(
    work_area: Optional[Tuple[int, int, int, int]],
    min_width: int,
    min_height: int,
) -> Tuple[int, int, int, int]:
    """A sensible normal rect for a window with no saved one.

    A window can end up filling its work area without
    :meth:`Api.window_toggle_maximize` saving a normal rect (a snap layout, or
    a window placed there by an older build).  Restoring to a centred 86 % of
    the work area is what a titled window would do.
    """
    min_width = max(1, int(min_width))
    min_height = max(1, int(min_height))
    if work_area is None:
        return (120, 90, max(min_width, 1200), max(min_height, 800))
    left, top, right, bottom = (int(v) for v in work_area)
    work_width = max(1, right - left)
    work_height = max(1, bottom - top)
    width = min(work_width, max(min_width, int(work_width * 0.86)))
    height = min(work_height, max(min_height, int(work_height * 0.86)))
    return (
        left + (work_width - width) // 2,
        top + (work_height - height) // 2,
        width,
        height,
    )


def _clamp_window_rect(
    rect: Tuple[int, int, int, int],
    min_width: int,
    min_height: int,
    work_area: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[int, int, int, int]:
    """Keep a restored window at least its minimum size and reachable.

    The saved normal rect is re-applied verbatim unless it would land off the
    current monitor (a laptop undocked from a second screen): then the top
    strip and left edge are pulled inside the work area so the window can
    still be grabbed.
    """
    x, y, width, height = (int(v) for v in rect)
    width = max(width, max(1, int(min_width)))
    height = max(height, max(1, int(min_height)))
    if work_area is not None:
        left, top, right, bottom = (int(v) for v in work_area)
        margin = 120
        if right - left >= margin:
            x = min(max(x, left - width + margin), right - margin)
        if bottom - top >= margin:
            y = min(max(y, top), bottom - margin)
    return (x, y, width, height)


class OrderStoreError(RuntimeError):
    """The SQLite mirror of manual order edits could not be written."""


#: How long the Orders view waits for ``state.db`` before it reports a lock.
#: The run thread keeps appending ``processed`` rows while the seller edits or
#: deletes, so the old 1–2 s defaults surfaced as "database is locked" and the
#: edit mirror silently vanished.  Five seconds matches ``state.StateStore``.
_ORDER_DB_TIMEOUT = 5.0
_ORDER_DB_BUSY_MS = 5000


class Api:
    """The Python ⇄ JavaScript bridge exposed as ``window.pywebview.api``."""

    def __init__(self) -> None:
        # Everything the app writes lives in one folder: ``<app>\data`` for a
        # shipped build (``%LOCALAPPDATA%\OrderCart\data`` when the programme
        # folder is read-only), the project root when running from source.
        # See app_paths.py - the window, the log and the resume DB all read it
        # from here instead of assuming the source layout.
        self.data_dir = app_paths.get_data_dir(ROOT)
        self.folders = ensure_dirs(self.data_dir)
        self.config: Dict[str, Any] = load_config(self._config_path())
        self.logger = configure_logging(self.folders["logs"])
        if os.path.abspath(self.data_dir) != os.path.abspath(ROOT):
            self.logger.info("data folder: %s", self.data_dir)
            if not app_paths.data_dir_is_portable(ROOT):
                self.logger.warning(
                    "data folder: the programme folder is read-only, using %s",
                    self.data_dir,
                )

        # A broken regex / out-of-range number is reported now, not in the
        # middle of a long run.
        self._config_problems = validate_config(self.config)
        for problem in self._config_problems:
            self.logger.warning("config: %s", problem)

        # A Windows handle can keep a removed account's paired-device file
        # open for the rest of a session.  Removal journals those files; this
        # is the one moment they can be unlinked, before any neonize client
        # opens a database again.
        try:
            from whatsapp.neonize_store import purge_pending_session_deletions
            purged = purge_pending_session_deletions(self.folders["state"], self.logger)
            if purged:
                self.logger.info(
                    "event=session_files_purged count=%d (deferred account removal)",
                    purged,
                )
        except Exception as exc:  # pragma: no cover - never block start-up
            self.logger.warning("could not finish deferred WhatsApp cleanup: %s", exc)

        # Old neonize DB names collided on Windows (Sales/sales, a+b/a_b).
        # Migrate once while the account list is known, before any session
        # opens a file.  Ambiguous names are left alone by the helper.
        try:
            from whatsapp.neonize_store import migrate_legacy_neonize_dbs
            migrate_legacy_neonize_dbs(
                self.folders["state"], self._configured_accounts(), self.logger
            )
        except Exception as exc:  # pragma: no cover - never block start-up
            self.logger.warning("could not migrate legacy WhatsApp session files: %s", exc)

        self._control = RunControl()
        self._worker: Optional[threading.Thread] = None
        self._running = threading.Event()
        self._paused = threading.Event()
        #: Makes ``start_extraction`` atomic from the ``_running`` check to the
        #: worker start: pywebview can dispatch two bridge calls concurrently,
        #: and without this the second call would replace ``self._control``
        #: while the first worker still holds the old one - the Stop button
        #: would then stop the phantom run and the real one becomes
        #: unstoppable.  Non-blocking acquisition, so a double press just
        #: gets the "already in progress" error instead of waiting.
        self._run_start_lock = threading.Lock()
        #: Serialises the read-modify-write of ``output.default_file``.  A row
        #: edit and a delete both rewrite the whole file; pywebview can
        #: dispatch two bridge calls at the same time, and without this lock
        #: the second rewrite would silently drop the first change.
        self._orders_lock = threading.RLock()
        self._window: Optional[webview.Window] = None
        #: Frameless-window bookkeeping.  ``_restore_rect`` is the normal rect
        #: captured before a custom maximize; ``_maximized`` mirrors it for the
        #: page's glyph; ``_resize`` holds the pointer-drag anchor while an
        #: edge/corner is being dragged (all values in *physical* pixels).
        self._maximized = False
        self._restore_rect: Optional[Tuple[int, int, int, int]] = None
        self._resize: Optional[Dict[str, Any]] = None

        # cumulative KPI counters for this run
        self._counts = {"total": 0, "success": 0, "failed": 0}

        # ProcessResult.ambiguous / .partial flags of the current session,
        # keyed by internal_id — the Orders view's "Needs review" filter reads
        # them through get_orders().  Session-scoped by design: nothing here is
        # written to disk, so after a restart only the persisted TRUNC / FAILED
        # statuses still mark those rows.
        self._review_flags: Dict[str, Dict[str, Any]] = {}
        #: Live auto-reply services, one per linked account.  The feature is
        #: lazy: importing this module never imports the OCR / network stack.
        self._auto_reply_services: Dict[str, Any] = {}
        self._auto_reply_lock = threading.RLock()
        # Auto reply always starts **stopped**.  The services die with the
        # process, so a remembered ``enabled: true`` would paint the switch ON
        # while nothing is listening; reset the flag before the page can read
        # it.  Only the seller's explicit Start turns it on again.
        self._reset_auto_reply_state()
        self._term_pac = TerminalPacman()
        #: How many pictures the last run put into the ``failed/`` folder.
        self._failed_count = 0

        # Last GitHub update check (cached for an hour so opening the window
        # twice does not hammer the API).  The lock makes the "check on start"
        # call idempotent when pywebview fires the ready event twice.
        self._update_cache: Optional[Dict[str, Any]] = None
        self._update_checked_at = 0.0
        self._update_lock = threading.Lock()

        # GitHub Releases channel (the shipped portable build).  The check runs
        # in a background thread and pushes setUpdateInfo(...); the download +
        # replacement runs in another thread and ends with os._exit(0).
        self._release_cache: Optional[Dict[str, Any]] = None
        self._release_checked_at = 0.0
        self._release_lock = threading.Lock()
        self._release_checking = False
        self._release_check_thread: Optional[threading.Thread] = None
        self._release_update_thread: Optional[threading.Thread] = None
        self._pending_release: Optional[Dict[str, Any]] = None

        self._update_flow: Any = None
        # NOTE: the prefetch fields below are a deliberately unwired path.
        # Downloading is an explicit, cancellable UI action (UpdateFlow); the
        # app never downloads on a check.  ``_staged_release`` / prefetch stay
        # as the reuse point the apply worker checks, and are simply never
        # populated by any background caller.
        self._release_staging = False
        self._release_prefetch_key = ""
        self._release_prefetch_done = threading.Event()
        self._release_prefetch_thread: Optional[threading.Thread] = None
        self._staged_release: Optional[Dict[str, Any]] = None
        self._staged_key = ""
        #: The release version an automatic install was already started for, so
        #: a repeated check cannot start the same download twice.
        self._auto_install_version = ""
        #: Periodic re-check timer (a long-running app still self-updates).
        self._recheck_stop = threading.Event()
        self._recheck_thread: Optional[threading.Thread] = None
        self._update_flow: Any = None
        try:
            cleanup_stale_update(ROOT)
        except Exception:  # a leftover temp folder must never stop the app
            pass

        # One-time, key-based activation (replaces the old username/password).
        # state/licence.json remembers the key on this PC; the seller's signed
        # ledger (published through git) is what makes a revocation reach us.
        self._licence = self._build_licence_checker()

        # Strict HWID-locked licences (msguard): one key, one PC, enforced by
        # the seller's own signed row and sealed into state/guard.bin.  The
        # verifier is local and free to construct; the online check runs in
        # main() before the window and every 30 minutes afterwards.
        self._guard = self._build_guard()
        self._guard_monitor: Optional[GuardMonitor] = None

        self.logger.info("OrderCart web started (root=%s)", ROOT)
        self.logger.info(
            "licence: %s", licence_summary(self._licence.status(check_online=False))
        )
        self.logger.info(
            "licence (msguard): %s",
            self._guard.summary(self._guard.status(check_online=False)),
        )

    # ------------------------------------------------------------------
    # JS plumbing
    # ------------------------------------------------------------------
    def bind_window(self, window: webview.Window) -> None:
        self._window = window

    def _js(self, snippet: str) -> None:
        """Evaluate a JavaScript snippet, ignoring teardown-time errors."""
        if self._window is None:
            return
        try:
            self._window.evaluate_js(snippet)
        except Exception:  # window already closing / no event loop yet
            pass

    def _emit_log(self, message: str) -> None:
        """appendLog('<json-escaped message>') — safe for quotes/newlines."""
        self._term_pac.log(message)
        self._js(f"appendLog({json.dumps(str(message))})")

    def _emit_stats(self, total: int, success: int, failed: int) -> None:
        self._js(f"updateStats({int(total)}, {int(success)}, {int(failed)})")

    def _emit_progress(self, index: int, total: int, elapsed: float = 0.0) -> None:
        """updateProgress(index, total, elapsed) — the Dashboard progress bar.
        All values are json-encoded so only literals ever reach evaluate_js."""
        self._js(f"updateProgress({json.dumps(int(index))}, "
                 f"{json.dumps(int(total))}, {json.dumps(round(elapsed, 1))})")

    # Live Extraction Visualizer events — sent to JS as
    # ``window.visualizer.emit(...)``, never directly via _js, so every
    # payload is a JSON literal.

    def _emit_visual(self, which: str, **kwargs: Any) -> None:
        """push one visualizer event to the dashboard."""
        self._js(f"window.visualizer.emit({json.dumps(which)}, "
                 f"{json.dumps(kwargs)})")

    def _emit_run_state(self, running: bool) -> None:
        self._emit_visual("run_state", running=running,
                          paused=bool(self._paused.is_set()))

    def _emit_running(self) -> None:
        """Tell the UI the run started/stopped (buttons + visualizer).

        Called from start/pause and from the worker's ``finally``, so it must
        never raise: the run state is already the source of truth here.
        """
        running = bool(self._running.is_set())
        paused = bool(self._paused.is_set())
        self._js(f"setRunning({json.dumps(running)}, {json.dumps(paused)})")
        self._emit_run_state(running)

    def _emit_stage(self, stage: int, label: str, detail: str) -> None:
        self._emit_visual("stage", stage=int(stage), label=label, detail=detail)

    def _emit_activity(self, result: Any, index: int, total: int) -> None:
        self._emit_visual("activity", result=result.to_dict(),
                          index=int(index), total=int(total))

    def _emit_ready(self) -> None:
        """Engine health + master file path + row count for the idle card."""
        import setup_check

        try:
            health = setup_check.runtime_health(self.config)
        except Exception as exc:  # pragma: no cover - probes never raise
            health = {"online": False, "waha": False, "docker": False,
                      "base_url": "", "error": str(exc)}

        online = bool(health.get("waha") or health.get("online"))
        engine = {
            "online": online,
            "session": (self.config.get("whatsapp_api", {}) or {}).get(
                "session_name", "default"),
            "status": (health.get("waha", False) and health.get("session", "WORKING"))
                      or "WORKING" if online else "OFFLINE",
        }
        if not online:
            engine["status"] = "OFFLINE"

        path = self._output_file()
        count = 0
        if os.path.isfile(path):
            try:
                if path.lower().endswith(".csv"):
                    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                        count = sum(1 for _ in fh) - 1
                        # Header line is not an order row.
                        if count < 0:
                            count = 0
                else:
                    with open(path, "r", encoding="utf-8-sig") as fh:
                        for line in fh:
                            line = line.strip()
                            if line and not line.lower().startswith("internal_id"):
                                count += 1
            except Exception:  # pragma: no cover - defensive
                pass

        self._emit_visual("ready", engine=engine, master_file=os.path.basename(path),
                          master_count=count)

    def _emit_target(self, start: int, end: int) -> None:
        self._emit_visual("target", start=int(start), end=int(end))

    # ------------------------------------------------------------------
    # Orders / data table API (called from JavaScript)
    # ------------------------------------------------------------------
    #: Columns sent to the UI table (subset of the CSV writer schema).
    _ORDER_COLUMNS = ("internal_id", "order_id", "name", "address", "status",
                      "timestamp", "account")

    def _config_path(self) -> str:
        """``config.yaml`` inside the writable data folder.

        A shipped build keeps the file in ``data/`` (see app_paths.py).  A
        portable copy built before that layout has it next to ``OrderCart.exe``;
        that copy is moved once, here, so the seller's settings survive the
        update (``migrate_legacy_layout`` in ``main()`` handles the folders).
        """
        target = os.path.join(self.data_dir, "config.yaml")
        if os.path.isfile(target):
            return target
        legacy = os.path.join(ROOT, "config.yaml")
        if os.path.isfile(legacy) and os.path.abspath(legacy) != os.path.abspath(target):
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                shutil.copy2(legacy, target)
                return target
            except OSError:
                # Read-only data folder: keep using the file we can read.
                return legacy
        return target

    def _output_file(self) -> str:
        """Absolute path of the configured output file (orders.csv / orders.txt)."""
        out_cfg = (self.config.get("output", {}) or {})
        default = out_cfg.get("default_file") or out_cfg.get("csv_file") or "orders.csv"
        if not os.path.isabs(default):
            default = os.path.join(self.data_dir, default)
        return default

    def _notepad_output_file(self) -> str:
        """Absolute path of the seller's plain "id,value" list ("" when unset)."""
        out_cfg = (self.config.get("output", {}) or {})
        name = str(out_cfg.get("notepad_file") or "").strip()
        if not name:
            return ""
        if not os.path.isabs(name):
            name = os.path.join(self.data_dir, name)
        return name

    @staticmethod
    def _normalise_row(row: Dict[str, str]) -> Dict[str, str]:
        """Reduce one CSV dict to the columns the table needs."""
        clean = {
            key: str(row.get(key) or "").strip() for key in Api._ORDER_COLUMNS
        }
        if not clean["status"]:
            clean["status"] = "OK" if clean["order_id"] else "UNKNOWN"
        return clean

    @staticmethod
    def _collapse_repeated_rows(rows: list) -> list:
        """Keep only rows from the LATEST scan per internal_id.

        Whenever the seller reprocesses a chat, the new scan's data must
        replace all older scans — even if the date is the same.  This groups
        rows by internal_id, finds the latest timestamp, and keeps only rows
        from that scan.  Older scans are discarded.
        """
        groups: Dict[str, list] = {}
        for row in rows:
            iid = str(row.get("internal_id") or "").strip()
            groups.setdefault(iid, []).append(row)

        kept: list = []
        for iid, group in groups.items():
            # Find the latest timestamp for this internal_id.
            latest_ts = max(str(r.get("timestamp") or "") for r in group)
            # Keep only rows from the latest scan.
            latest_rows = [
                r for r in group
                if str(r.get("timestamp") or "") == latest_ts
            ]
            # If the latest scan has only one row per order_id, keep them all.
            # If it has multiple rows with the same order_id, keep the richest.
            seen_ids: set = set()
            for row in latest_rows:
                oid = str(row.get("order_id") or "").strip()
                if oid and oid in seen_ids:
                    continue
                if oid:
                    seen_ids.add(oid)
                kept.append(row)
        return kept

    @staticmethod
    def _collapse_crop_rows(rows: list) -> list:
        """Fold a cropped order id into the full id it belongs to (chat 2446).

        The customer sent the same order twice - the whole screen and a crop -
        and the append-only file holds a row for each.  Two ids then looked like
        a *multi-order* chat and the table replaced the id with the customer's
        name.  A plain id that is the **strict prefix** of a longer plain id in
        the same chat is that order, so the same rule the orchestrator applies
        before writing (``collapse_duplicate_crops``) runs on the rows here too,
        and the crop's name / address fill the full row's gaps.

        A ``TRUNC:`` row is never folded: it may be a genuinely different order
        whose screenshot was cut, and the table deliberately keeps TRUNC + id.
        """
        groups: Dict[str, list] = {}
        for row in rows:
            groups.setdefault(
                str(row.get("internal_id") or "").strip(), []
            ).append(row)

        kept: list = []
        for group in groups.values():
            if len(group) < 2:
                kept.extend(group)
                continue
            proxies = []
            for row in group:
                order_id = str(row.get("order_id") or "").strip()
                if order_id.upper().startswith("TRUNC:"):
                    # Not a full id: keep the row untouched.
                    proxies.append({"value": "", "name": "", "address": ""})
                    continue
                proxies.append({
                    "value": order_id,
                    "name": str(row.get("name") or ""),
                    "address": str(row.get("address") or ""),
                })
            survivors = {id(proxy) for proxy in collapse_duplicate_crops(proxies)}
            for row, proxy in zip(group, proxies):
                if id(proxy) not in survivors:
                    continue
                if str(proxy.get("name") or "").strip():
                    row["name"] = str(proxy.get("name"))
                if str(proxy.get("address") or "").strip():
                    row["address"] = str(proxy.get("address"))
                kept.append(row)
        return kept

    @staticmethod
    def _collapse_multi_order_rows(rows: list) -> list:
        """Collapse chats that carry 2+ distinct non-TRUNC order ids into ONE row.

        For chats with multiple distinct orders: collect the customer's **name**
        (the most common one), else the **address**, else stay blank and flag
        for review. Never output multiple order ids — they'd look like a
        single-order chat to the seller.

        The CSV file on disk is untouched; only the table/export view collapses.
        A collapsed row carries no order id and no status, so deleting it
        removes every row of that internal id.
        """
        groups: Dict[str, list] = {}
        for row in rows:
            groups.setdefault(str(row.get("internal_id") or "").strip(), []).append(row)

        kept: list = []
        for internal_id, group in groups.items():
            ok_ids = [
                str(row.get("order_id") or "").strip()
                for row in group
                if str(row.get("status") or "").strip().upper() == "OK"
                and str(row.get("order_id") or "").strip()
                and not str(row.get("order_id") or "").strip().upper().startswith("TRUNC:")
            ]
            if len(set(ok_ids)) < 2:
                # Fewer than 2 distinct non-TRUNC order ids: keep rows as-is.
                # This preserves single-order chats and TRUNC + completed pairs.
                kept.extend(group)
                continue

            # 2+ distinct non-TRUNC order ids: collapse to one row.
            names = [str(row.get("name") or "").strip() for row in group]
            addresses = [str(row.get("address") or "").strip() for row in group]
            present_names = [n for n in names if n]
            present_addresses = [a for a in addresses if a]

            def pick(values):
                counts: Dict[str, int] = {}
                first_seen: Dict[str, str] = {}
                for v in values:
                    key = v.casefold()
                    counts[key] = counts.get(key, 0) + 1
                    first_seen.setdefault(key, v)
                best_key = None
                for key in first_seen:
                    if best_key is None or counts[key] > counts[best_key]:
                        best_key = key
                return first_seen[best_key] if best_key is not None else ""

            if present_names:
                chosen = pick(present_names)
                kind = "MULTI: names differ" if len({n.casefold() for n in present_names}) > 1 else ""
                notice = (
                    f"{kind} - {len(set(ok_ids))} orders in this chat "
                    f"({'the names differ' if kind else 'the same name'}); "
                    f"the list used the name '{chosen}'"
                ) if kind else ""
            elif present_addresses:
                chosen = pick(present_addresses)
                kind = "MULTI: no name"
                notice = (
                    f"{kind} - {len(set(ok_ids))} orders in this chat, "
                    f"no customer name detected; the list used the address"
                )
            else:
                chosen = ""
                kind = "MULTI: no name"
                notice = (
                    f"{kind} - {len(set(ok_ids))} orders in this chat, "
                    f"no customer name and no address detected"
                )

            latest = max(group, key=lambda r: str(r.get("timestamp") or ""))
            name = chosen if kind != "MULTI: no name" else ""
            address = chosen if kind == "MULTI: no name" else ""
            kept.append({
                "internal_id": internal_id,
                "order_id": "",
                "name": name,
                "address": address,
                "status": "",
                "timestamp": str(latest.get("timestamp") or ""),
                "ambiguous": True,
                "partial": False,
                "review_reason": notice,
            })

        kept.sort(key=lambda r: str(r.get("timestamp") or "") or str(r.get("internal_id") or ""))
        return kept


    @staticmethod
    def _drop_stale_failed_rows(rows: list) -> list:
        """Hide a ``FAILED`` row once the same chat was extracted successfully.

        ``FAILED`` means *nothing* was extracted for that internal id, so the
        row is stale as soon as any other row carries the same id.  Chat 1935
        is the example: the 15:15 run wrote ``FAILED`` (the customer's two
        pictures are photos to be framed, not order screens), the 15:32
        reprocess wrote the id the seller typed, and the table showed both —
        with the stale ``FAILED`` row landing the chat under "Needs review".
        A chat whose *only* row is ``FAILED`` keeps it (that is the real
        failure the seller has to fix).  The file itself is left untouched;
        the row can still be removed with Delete.
        """
        succeeded = {
            str(row.get("internal_id") or "").strip()
            for row in rows
            if str(row.get("status") or "").strip().upper() != "FAILED"
        }
        return [
            row
            for row in rows
            if str(row.get("status") or "").strip().upper() != "FAILED"
            or str(row.get("internal_id") or "").strip() not in succeeded
        ]

    # ------------------------------------------------------------------
    # Manual order edits (SQLite mirror)
    # ------------------------------------------------------------------
    #: Older value-pinned mirror kept for ``apply_correction`` /
    #: ``apply_order_edit`` callers.  The Orders table now saves through the
    #: row-keyed ``order_rows`` store below, whose records always win.
    _ORDER_EDITS_DDL = (
        "CREATE TABLE IF NOT EXISTS order_edits ("
        "internal_id TEXT NOT NULL, pin_order_id TEXT NOT NULL, "
        "pin_status TEXT NOT NULL, new_order_id TEXT NOT NULL, "
        "new_name TEXT NOT NULL, new_address TEXT NOT NULL, "
        "new_status TEXT NOT NULL, updated_at TEXT NOT NULL, "
        "PRIMARY KEY (internal_id, pin_order_id, pin_status))"
    )

    #: The row-keyed store the Orders table edits.  ``order_edits`` above is the
    #: older value-based mirror kept for compatibility; this table is the
    #: authoritative SQLite record of a *displayed row*: one primary key per
    #: row (``<internal id>#<index>``, stable across refreshes and re-scans),
    #: all four editable fields, and ``edited_by_user`` so a later scan can
    #: never quietly take the seller's value back.
    _ORDER_ROWS_DDL = (
        "CREATE TABLE IF NOT EXISTS order_rows ("
        "row_key TEXT PRIMARY KEY, internal_id TEXT NOT NULL, "
        "order_id TEXT NOT NULL, name TEXT NOT NULL, address TEXT NOT NULL, "
        "status TEXT NOT NULL, timestamp TEXT NOT NULL, "
        "edited_by_user INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL)"
    )

    def _order_edits_path(self) -> str:
        return os.path.join(
            self.folders.get("state") or self.data_dir, "state.db"
        )

    def _connect_order_db(self, *, write: bool = False) -> sqlite3.Connection:
        """Open the SQLite DB that holds the order-edit mirror.

        Every connection gets an explicit ``busy_timeout`` because the run
        thread writes ``processed`` rows into the same file; a UI read or an
        edit then waits for the writer instead of failing with "database is
        locked".  The journal mode is deliberately left at SQLite's default:
        the data folder can sit in a synced/portable location where WAL's
        extra ``-wal`` / ``-shm`` files are a liability.  The caller owns the
        connection and must close it.
        """
        path = self._order_edits_path()
        if write:
            folder = os.path.dirname(path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            con = sqlite3.connect(path, timeout=_ORDER_DB_TIMEOUT)
        else:
            if not os.path.isfile(path):
                raise FileNotFoundError(path)
            con = sqlite3.connect(
                f"file:{path}?mode=ro", uri=True, timeout=_ORDER_DB_TIMEOUT
            )
        try:
            con.execute(f"PRAGMA busy_timeout={_ORDER_DB_BUSY_MS}")
            if write:
                con.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            con.close()
            raise
        return con

    def _save_order_edit(
        self,
        internal_id: str,
        pin_order_id: str,
        pin_status: str,
        final_values: Dict[str, str],
        final_status: str,
    ) -> Tuple[str, str]:
        """Mirror a confirmed manual edit into ``state.db``.

        The write is one transaction.  A failure is **not** swallowed: the
        caller turns :class:`OrderStoreError` into a visible error (row editor)
        or warning (an id-only correction whose CSV write already succeeded),
        because an edit that only reached the CSV would be overwritten by the
        next reprocess.

        The previous override this row carried is removed first, and its
        **original** pin is reused.  Editing the same row twice (``A → B``,
        then ``B → C``) used to leave both mirror rows behind; on an equal
        ``updated_at`` second the older one could win and the second edit
        disappeared.  Keeping the original pin (``A → C``) also lets the
        override survive a reprocess that restores the old ``A`` row.

        Returns ``(pin_order_id, pin_status)`` actually stored, so a failed
        file rewrite can roll the exact row back.
        """
        iid = str(internal_id or "").strip()
        pin = str(pin_order_id or "").strip()
        final_pin = pin
        final_pin_status = str(pin_status or "").strip().upper()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            con = self._connect_order_db(write=True)
            try:
                with con:                       # commit on success, rollback on error
                    con.execute(self._ORDER_EDITS_DDL)
                    if pin:
                        # Follow an existing A→B override back to its original
                        # pin, so B→C becomes A→C instead of a second row.
                        previous = con.execute(
                            "SELECT pin_order_id, pin_status FROM order_edits "
                            "WHERE internal_id=? AND new_order_id=? "
                            "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                            (iid, pin),
                        ).fetchone()
                        if previous and str(previous[0] or "").strip():
                            final_pin = str(previous[0]).strip()
                            final_pin_status = str(
                                previous[1] or final_pin_status
                            ).strip().upper()
                        con.execute(
                            "DELETE FROM order_edits WHERE internal_id=? "
                            "AND (pin_order_id=? OR new_order_id=?)",
                            (iid, pin, pin),
                        )
                    con.execute(
                        "INSERT OR REPLACE INTO order_edits "
                        "(internal_id, pin_order_id, pin_status, new_order_id, "
                        " new_name, new_address, new_status, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            iid,
                            final_pin,
                            final_pin_status,
                            str(final_values.get("order_id") or "").strip(),
                            str(final_values.get("name") or "").strip(),
                            str(final_values.get("address") or "").strip(),
                            str(final_status or "").strip().upper(),
                            now,
                        ),
                    )
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            self.logger.warning(
                "event=order_edit_db_failed internal_id=%s error=%s", iid, exc
            )
            raise OrderStoreError(str(exc)) from exc
        return final_pin, final_pin_status

    def _forget_order_edit(
        self, internal_id: str, pin_order_id: str, pin_status: str
    ) -> None:
        """Remove the exact mirror row a failed save just wrote (rollback)."""
        path = self._order_edits_path()
        if not os.path.isfile(path):
            return
        try:
            con = self._connect_order_db(write=True)
            try:
                with con:
                    con.execute(
                        "DELETE FROM order_edits WHERE internal_id=? "
                        "AND pin_order_id=? AND pin_status=?",
                        (
                            str(internal_id or "").strip(),
                            str(pin_order_id or "").strip(),
                            str(pin_status or "").strip().upper(),
                        ),
                    )
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:   # the file write already failed
            self.logger.warning(
                "event=order_edit_rollback_failed internal_id=%s error=%s",
                internal_id, exc,
            )

    def _order_edits(self) -> list:
        """All mirrored manual edits, newest first.

        A read failure is logged (never silently folded into ``[]``) and still
        answers ``[]`` so a damaged DB cannot hide the order file itself.
        """
        path = self._order_edits_path()
        if not os.path.isfile(path):
            return []
        try:
            con = self._connect_order_db(write=False)
            try:
                rows = con.execute(
                    "SELECT internal_id, pin_order_id, pin_status, "
                    "new_order_id, new_name, new_address, new_status, "
                    "updated_at FROM order_edits "
                    "ORDER BY updated_at DESC, rowid DESC"
                ).fetchall()
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            self.logger.warning("event=order_edits_read_failed error=%s", exc)
            return []
        return [row for row in rows if row[0]]

    def _saved_order_rows(self) -> Dict[str, dict]:
        """Every row the seller edited, keyed by its stable display row key.

        A missing table (an install that never edited a row) is normal and
        answers ``{}`` quietly. A real read failure is logged and still answers
        ``{}`` so a damaged DB cannot hide the output file itself.
        """
        path = self._order_edits_path()
        if not os.path.isfile(path):
            return {}
        try:
            con = self._connect_order_db(write=False)
            try:
                rows = con.execute(
                    "SELECT row_key, internal_id, order_id, name, address, "
                    "status, timestamp, edited_by_user, updated_at "
                    "FROM order_rows"
                ).fetchall()
            finally:
                con.close()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return {}
            self.logger.warning("event=order_rows_read_failed error=%s", exc)
            return {}
        except (sqlite3.Error, OSError) as exc:
            self.logger.warning("event=order_rows_read_failed error=%s", exc)
            return {}
        result: Dict[str, dict] = {}
        for row in rows:
            key = str(row[0] or "").strip()
            if not key:
                continue
            result[key] = {
                "row_key": key,
                "internal_id": str(row[1] or ""),
                "order_id": str(row[2] or ""),
                "name": str(row[3] or ""),
                "address": str(row[4] or ""),
                "status": str(row[5] or ""),
                "timestamp": str(row[6] or ""),
                "edited_by_user": bool(row[7]),
                "updated_at": str(row[8] or ""),
            }
        return result

    def _assign_row_keys(self, rows: list) -> None:
        """Give every displayed row a stable primary key.

        The key is ``<internal id>#<index within that chat>``, assigned after
        the view collapsed repeated scans and multi-order chats.  A reprocess
        appends new file rows but leaves the *displayed* order of a chat
        unchanged, so the edited row keeps the same key and the SQLite record
        still finds it.
        """
        seen: Dict[str, int] = {}
        for row in rows:
            iid = str(row.get("internal_id") or "").strip() or "_"
            index = seen.get(iid, 0)
            seen[iid] = index + 1
            row["row_key"] = f"{iid}#{index}"

    def _apply_saved_order_rows(self, rows: list) -> list:
        """Let row-keyed SQLite edits win over the file, even after a re-scan."""
        saved = self._saved_order_rows()
        self._assign_row_keys(rows)
        if not saved:
            for row in rows:
                row["edited_by_user"] = False
            return rows
        present = set()
        by_iid: Dict[str, list] = {}
        for row in rows:
            by_iid.setdefault(
                str(row.get("internal_id") or "").strip(), []
            ).append(row)
        for row in rows:
            key = str(row.get("row_key") or "")
            present.add(key)
            record = saved.get(key)
            if not record:
                # A reprocess can change a chat's row order.  When the chat has
                # exactly one displayed row there is no ambiguity: still find
                # its saved record by internal id so the edit cannot be lost.
                iid = str(row.get("internal_id") or "").strip()
                if len(by_iid.get(iid, [])) == 1:
                    record = next(
                        (value for value in saved.values()
                         if value["internal_id"] == iid),
                        None,
                    )
            if not record:
                row["edited_by_user"] = False
                continue
            for field in ("internal_id", "order_id", "name", "address", "status"):
                row[field] = record[field]
            row["edited_by_user"] = True
            row["updated_at"] = record["updated_at"]
        # A row the seller edited stays visible even if a fresh scan (or an
        # external CSV edit) left no file row behind it.  Delete clears these
        # records too, so this is not a way for removed rows to come back.
        for key, record in saved.items():
            if key in present:
                continue
            row = dict(record)
            row["edited_by_user"] = True
            row.setdefault("ambiguous", False)
            row.setdefault("partial", False)
            row.setdefault("review_reason", "")
            rows.append(row)
        return rows

    def _apply_order_edits(self, rows: list) -> list:
        """Overlay confirmed manual edits onto freshly read output rows.

        The CSV stays the source of truth; the mirror only re-applies a value
        when the row still matches the pinned or the saved identity and no
        newer reprocess has written over it.  That keeps a manual correction
        visible across refreshes and restarts without fighting the run loop.
        """
        edits = self._order_edits()
        if not edits:
            return rows
        for row in rows:
            iid = str(row.get("internal_id") or "").strip()
            oid = str(row.get("order_id") or "").strip()
            status = str(row.get("status") or "").strip().upper()
            row_ts = str(row.get("timestamp") or "")
            for edit in edits:
                if str(edit[0]).strip() != iid:
                    continue
                pin = (str(edit[1]).strip(), str(edit[2]).strip().upper())
                new = (str(edit[3]).strip(), str(edit[6]).strip().upper())
                if (oid, status) not in (pin, new):
                    # Filling an empty cell: a reprocess may put back the old
                    # empty id with its FAILED / fallback status.  That is still
                    # the same row the seller edited, so the mirror must find
                    # it again instead of silently losing the manual value.
                    if not (not pin[0] and new[0] and not oid):
                        continue
                    if status not in (pin[1], new[1], "FAILED"):
                        continue
                if row_ts and str(edit[7]) < row_ts:
                    continue                    # a newer scan wins
                row["order_id"] = str(edit[3]).strip()
                row["name"] = str(edit[4]).strip()
                row["address"] = str(edit[5]).strip()
                row["status"] = str(edit[6]).strip() or "OK"
                row["manual_edit"] = True
                break
        return rows

    def _delete_order_edit_mirrors(self, pairs: List[tuple]) -> Optional[str]:
        """Forget manual-edit overrides for rows that were just deleted.

        ``output.default_file`` is the Orders store; ``processed`` is resume
        state and deliberately stays untouched.  ``order_edits`` is a third,
        narrower thing: an override that ``get_orders()`` replays over a row
        that still exists.  Leaving an override behind after Delete lets a
        later Reprocess resurrect the very row the seller removed (chat 16967:
        edit the FAILED row, delete it, re-scan, and the old id/name/address
        came back with ``manual_edit=True``).

        A pair is ``(internal_id, order_id, status)`` with the same meaning as
        :meth:`_delete_many`: an id pins one row of a multi-order chat, a
        status pins an id-less row, and both empty means the whole chat.  An
        override is removed when either its original pin or its saved value
        matches the deleted row.

        Returns ``None`` on success or the DB error text.  The file delete has
        already happened, so the caller reports the error as a warning instead
        of pretending the row is still there.
        """
        wanted: List[tuple] = []
        for pair in pairs or []:
            if not pair:
                continue
            iid = str(pair[0] or "").strip()
            oid = str(pair[1] or "").strip() if len(pair) > 1 else ""
            st = str(pair[2] or "").strip().upper() if len(pair) > 2 else ""
            if iid:
                wanted.append((iid, oid, st))
        if not wanted:
            return None
        path = self._order_edits_path()
        if not os.path.isfile(path):
            return None
        try:
            con = self._connect_order_db(write=True)
            try:
                with con:
                    for iid, oid, st in wanted:
                        if oid:
                            con.execute(
                                "DELETE FROM order_edits WHERE internal_id=? "
                                "AND (pin_order_id=? OR new_order_id=?)",
                                (iid, oid, oid),
                            )
                        elif st:
                            con.execute(
                                "DELETE FROM order_edits WHERE internal_id=? "
                                "AND (pin_status=? OR new_status=?)",
                                (iid, st, st),
                            )
                        else:
                            con.execute(
                                "DELETE FROM order_edits WHERE internal_id=?",
                                (iid,),
                            )
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            self.logger.warning(
                "event=order_edit_db_delete_failed rows=%d error=%s",
                len(wanted), exc,
            )
            return str(exc)
        return None

    def _delete_saved_order_rows(self, pairs: List[tuple]) -> Optional[str]:
        """Forget row-keyed SQLite edits for rows that were just deleted.

        A saved record is replayed over the display after every collapse, so
        leaving it behind would put a deleted row straight back on the table.
        A pair is ``(internal_id, order_id[, status])``; an id-less row is
        pinned by its status, and an empty pin means the whole chat.
        """
        wanted: List[tuple] = []
        for pair in pairs or []:
            if not pair:
                continue
            iid = str(pair[0] or "").strip()
            oid = str(pair[1] or "").strip() if len(pair) > 1 else ""
            st = str(pair[2] or "").strip().upper() if len(pair) > 2 else ""
            if iid:
                wanted.append((iid, oid, st))
        if not wanted:
            return None
        path = self._order_edits_path()
        if not os.path.isfile(path):
            return None
        try:
            con = self._connect_order_db(write=True)
            try:
                with con:
                    con.execute(self._ORDER_ROWS_DDL)
                    for iid, oid, st in wanted:
                        if oid:
                            con.execute(
                                "DELETE FROM order_rows WHERE internal_id=? "
                                "AND order_id=?", (iid, oid),
                            )
                        elif st:
                            con.execute(
                                "DELETE FROM order_rows WHERE internal_id=? "
                                "AND status=?", (iid, st),
                            )
                        else:
                            con.execute(
                                "DELETE FROM order_rows WHERE internal_id=?",
                                (iid,),
                            )
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            self.logger.warning(
                "event=order_rows_delete_failed rows=%d error=%s",
                len(wanted), exc,
            )
            return str(exc)
        return None

    def _last_scanned_map(self) -> Dict[str, str]:
        """Map ``internal_id`` -> latest processed timestamp across accounts.

        The output file records when a row was *first written*, so a re-scan
        of an already-saved order keeps its original date.  The state DB is
        the only place that records when a chat was last scanned; the Orders
        view uses this map for its "Last scanned" date filter.

        A missing DB yields ``{}``.  A locked/broken one is logged and also
        yields ``{}`` so the table still renders from the order file.
        """
        db_path = os.path.join(self.folders["state"], "state.db")
        if not os.path.isfile(db_path):
            return {}
        try:
            con = self._connect_order_db(write=False)
            try:
                rows = con.execute(
                    "SELECT CAST(id AS TEXT), MAX(timestamp) FROM processed "
                    "WHERE timestamp IS NOT NULL AND timestamp != '' "
                    "GROUP BY id"
                ).fetchall()
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            self.logger.warning("event=last_scanned_read_failed error=%s", exc)
            return {}
        return {str(row[0]): str(row[1]) for row in rows if row[0] is not None}

    def _read_output_rows(self, path: str) -> list:
        """Every row the output file holds, exactly as stored (no collapsing).

        ``get_orders()`` is the *display* view: it drops stale ``FAILED`` rows,
        keeps one scan per internal id and collapses a chat with 2+ orders into
        one id-less row.  A correction needs the raw rows instead, because a
        pasted id must never overwrite several orders that the collapsed row no
        longer shows.  A missing or malformed file yields ``[]``, never an error.
        """
        rows: list = []
        try:
            if path.lower().endswith(".csv"):
                with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                    for row in csv.DictReader(fh):
                        try:
                            rows.append(self._normalise_row(row))
                        except Exception:  # pragma: no cover - defensive
                            continue
            else:
                # Notepad format: "<internal_id>,<value>" where value may carry
                # a status prefix (TRUNC: / NAME: / ADDR:) or be "FAILED".
                with open(path, "r", encoding="utf-8-sig") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line or line.lower().startswith("internal_id"):
                            continue
                        parts = line.split(",", 1)
                        if len(parts) != 2:
                            continue
                        internal_id, value = parts[0].strip(), parts[1].strip()
                        # Decode the Notepad value encoding (see
                        # output/writer.py: TRUNC:x / NAME:… / ADDR:… / FAILED).
                        if ":" in value:
                            prefix, _, rest = value.partition(":")
                            prefix = prefix.strip().upper()
                            if prefix == "TRUNC":
                                status, order_id, name, address = "TRUNC", value, "", ""
                            elif prefix == "NAME":
                                status, order_id = "FALLBACK_NAME", ""
                                name, address = rest.strip(), ""
                            elif prefix == "ADDR":
                                status, order_id = "FALLBACK_ADDRESS", ""
                                name, address = "", rest.strip()
                            else:  # plain value, no known prefix
                                status, order_id, name, address = "OK", value, "", ""
                        elif value.upper() == "FAILED":
                            status, order_id, name, address = "FAILED", "", "", ""
                        else:
                            status, order_id, name, address = "OK", value, "", ""
                        rows.append({
                            "internal_id": internal_id,
                            "order_id": order_id,
                            "name": name,
                            "address": address,
                            "status": status,
                            "timestamp": "",
                        })
        except Exception as exc:
            self.logger.warning("get_orders failed for %s: %s", path, exc)
            return []
        return rows

    def get_orders(self) -> list:
        """Read the extracted-orders file and return a list of row dicts.

        Columns: ``internal_id, order_id, name, address, status, timestamp``.
        Both output writers are supported:

        * ``orders.csv`` — read through :mod:`csv` (header row included in the
          file itself).
        * ``orders.txt`` (Notepad format ``internal_id,value``) — the value is
          decoded back into a status + order id (``TRUNC:…`` → TRUNC, etc.).
        Missing file → empty list; a malformed line is skipped, never fatal.
        """
        path = self._output_file()
        if not os.path.isfile(path):
            return []

        rows = self._read_output_rows(path)
        rows = self._apply_order_edits(rows)

        # The file is append-only: a failed chat keeps its FAILED line after a
        # later successful reprocess, and every identical reprocess appends
        # another copy of the same row.  Neither belongs in the seller's table
        # (or in the exports built from it) — see the two helpers.
        rows = self._drop_stale_failed_rows(self._collapse_repeated_rows(rows))
        # One order sent twice (whole screen + crop) is one row, not a
        # multi-order chat (chat 2446).
        rows = self._collapse_crop_rows(rows)

        # Session-scoped ProcessResult flags so the Orders view can offer the
        # "Needs review" filter (ambiguous || partial || TRUNC || FAILED).
        for row in rows:
            flags = self._review_flags.get(str(row.get("internal_id") or ""), {})
            row["ambiguous"] = bool(flags.get("ambiguous", False))
            row["partial"] = bool(flags.get("partial", False))
            # Which check the row needs, when the run labelled it
            # ("MULTI: names differ" / "MULTI: name missing" / "MULTI: no name").
            row["review_reason"] = str(flags.get("reason", "") or "")

        # For chats with 2+ distinct non-TRUNC order ids: collapse to ONE row
        # showing the customer's name (else address, else blank + review flag).
        # The CSV file on disk is untouched; only the table/export view collapses.
        # Deleting a collapsed row removes every row of that internal id.
        rows = self._collapse_multi_order_rows(rows)

        # Row-keyed SQLite edits are the final word: a reprocess can append a
        # fresh scan underneath, but the seller's saved value stays on screen.
        rows = self._apply_saved_order_rows(rows)

        # Latest scan date per internal id (state DB) — the Orders date
        # filter can use it even when the row's own timestamp is old.
        last_scanned = self._last_scanned_map()
        for row in rows:
            row["last_scanned"] = last_scanned.get(
                str(row.get("internal_id") or ""), ""
            )

        # Newest rows first if timestamps are present.  The original file
        # order breaks the tie (multi-order rows of one chat share a
        # timestamp), so the table never shuffles them between refreshes.
        for position, row in enumerate(rows):
            row["_position"] = position

        def _row_sort_key(r: dict) -> tuple:
            ts = r.get("timestamp") or r.get("last_scanned") or ""
            try:
                numeric_id = int(str(r.get("internal_id") or "").strip())
            except (ValueError, TypeError):
                numeric_id = 0
            return (
                ts,
                numeric_id,
                -r.get("_position", 0),
            )

        rows.sort(key=_row_sort_key, reverse=True)
        for row in rows:
            row.pop("_position", None)
        return rows

    def apply_correction(
        self,
        internal_id: Any,
        corrected_value: Any,
        current_value: Any = None,
    ) -> Dict[str, Any]:
        """Rewrite one row of the output file with the seller's corrected Order ID.

        Called by the Orders view when an inline correction is saved (Enter or
        the editor's ✓ button).
        The actual file rewrite is delegated to
        :func:`output.corrections.apply_corrections` — that module is frozen and
        already tested, so this method only validates, logs and refreshes.

        Parameters
        ----------
        internal_id:
            The chat's internal id (``"12988"``) — the row key in the output file.
        corrected_value:
            The Order ID pasted by the seller.  An accidental ``TRUNC:`` prefix
            is stripped so the stored value is the bare id.
        current_value:
            The value the row holds right now.  A chat can carry several
            orders (one output row each), so this pins the correction to the
            one row the seller is actually looking at.

        An **unpinned** correction is refused for a chat whose file holds two
        or more distinct order ids: the Orders table shows such a chat as one
        id-less ``MULTI`` row, and writing the pasted id to every row would
        merge two real orders into one.  A short id that is the prefix of a
        longer id in the same chat is the same order (the crop rule), so such a
        pair still counts as one.

        Returns
        -------
        dict
            ``{"ok", "error"?, "changed", "internal_id", "order_id", "orders"}``
            where ``orders`` is the refreshed row list so the table can
            re-render immediately without a second round-trip.
        """
        iid = str(internal_id or "").strip()
        new_value = str(corrected_value or "").strip()
        if new_value.upper().startswith("TRUNC:"):
            new_value = new_value[6:].strip()

        def _fail(error: str) -> Dict[str, Any]:
            return {"ok": False, "error": error, "changed": 0,
                    "internal_id": iid, "order_id": "",
                    "orders": self.get_orders()}

        if not iid:
            return _fail("internal_id is required")
        if not new_value:
            return _fail("corrected value is empty")
        # A correction is a read-modify-write of the live output file.  While
        # a run is appending rows it can drop them, so refuse like delete.
        if self._running.is_set():
            return _fail("a run is in progress - stop it before editing orders")

        path = self._output_file()
        raw_rows = self._read_output_rows(path)
        chat_rows = [
            row for row in raw_rows
            if str(row.get("internal_id") or "").strip() == iid
        ]
        if not chat_rows:
            return _fail(f"chat {iid} is not in the output file")

        current = self.get_orders()
        old_value = next(
            (str(r.get("order_id") or "") for r in current
             if str(r.get("internal_id") or "") == iid),
            "",
        )

        # The table can show a value that lives in the SQLite mirror rather
        # than in the file (a reprocess restored the old scan underneath it).
        # The rewrite must be pinned to the *file's* row: pinning the mirrored
        # value matched nothing, so the next correction was silently lost.
        ui_value = str(current_value or "").strip()
        file_ids = {
            str(row.get("order_id") or "").strip() for row in chat_rows
        }
        if not ui_value:
            match = None                 # legacy unpinned correction
        elif ui_value in file_ids:
            match = ui_value
        else:
            mirrored_pin = next(
                (
                    str(edit[1]).strip() for edit in self._order_edits()
                    if str(edit[0]).strip() == iid
                    and str(edit[3]).strip() == ui_value
                    and str(edit[1]).strip() in file_ids
                ),
                "",
            )
            if mirrored_pin:
                match = mirrored_pin
            else:
                return _fail("that row is no longer in the output file")

        target_row = next(
            (
                row for row in chat_rows
                if (not match
                    or str(row.get("order_id") or "").strip() == match)
            ),
            None,
        )
        # The row's stored status before the rewrite is part of the mirror's
        # pin.  Without it an id-less FAILED row could not be recognised again
        # after a reprocess restored its old empty value.
        old_status = str((target_row or {}).get("status") or "").strip().upper()

        # A chat with several orders is shown as ONE row carrying no order id
        # (``_collapse_multi_order_rows``), so the table cannot say how many
        # orders the file really holds.  An unpinned id is written to *every*
        # row of the chat, which merged two real orders into one (chat 2569) -
        # refuse instead of corrupting the file.  A short id that is the prefix
        # of a longer id in the same chat is the same order (the crop rule in
        # output/writer.py), so only the longest of such a pair counts.
        if not match:
            plain_ids = {
                str(row.get("order_id") or "").strip()
                for row in chat_rows
                if str(row.get("status") or "").strip().upper() == "OK"
                and str(row.get("order_id") or "").strip().replace(" ", "").isdigit()
                and not str(row.get("order_id") or "").strip().upper().startswith("TRUNC:")
            }
            owners = {
                pid
                for pid in plain_ids
                if not any(
                    other != pid and other.startswith(pid) for other in plain_ids
                )
            }
            if len(owners) > 1:
                return _fail(
                    f"chat {iid} holds {len(owners)} orders - one order id "
                    "cannot stand for all of them"
                )

        try:
            with self._orders_lock:
                changed = apply_corrections(
                    path,
                    {iid: new_value},
                    output_format=None,
                    config=self.config,
                    matches={iid: match} if match else None,
                )
        except Exception as exc:
            self.logger.warning("event=correction_failed internal_id=%s error=%s",
                                iid, exc)
            return _fail(str(exc))

        # The seller's plain Notepad list holds the same rows — keep it in
        # sync so the two files never disagree.  A failure here is logged
        # but never invalidates the correction that was just saved.
        notepad_path = self._notepad_output_file()
        if notepad_path and os.path.isfile(notepad_path):
            try:
                notepad_mode = str(
                    (self.config.get("output", {}) or {}).get("notepad_mode")
                    or "append"
                )
                apply_corrections(
                    notepad_path,
                    {iid: new_value},
                    output_format=None,
                    config=self.config,
                    matches={iid: match} if match else None,
                    notepad_mode=notepad_mode,
                )
            except Exception as exc:
                self.logger.warning(
                    "event=correction_notepad_failed internal_id=%s error=%s", iid, exc
                )

        # Mirror the confirmed id into the state DB as well, so a later
        # reprocess cannot silently bring back the old (wrong) id.  The CSV
        # is already correct, so a DB failure is surfaced as a warning instead
        # of a fake "save failed" (which would make the seller repeat it).
        db_error: Optional[str] = None
        try:
            self._save_order_edit(
                iid, match or "", old_status,
                {
                    "order_id": new_value,
                    "name": str((target_row or {}).get("name") or "").strip(),
                    "address": str((target_row or {}).get("address") or "").strip(),
                },
                "OK",
            )
        except OrderStoreError as exc:
            db_error = str(exc)

        # Required audit trail (logs/ordercart.log, INFO, source=ui).
        self.logger.info("event=correction internal_id=%s old=%s new=%s source=ui",
                         iid, old_value, new_value)

        result: Dict[str, Any] = {
            "ok": True,
            "changed": int(changed),
            "internal_id": iid,
            "order_id": new_value,
            "orders": self.get_orders(),
        }
        if db_error:
            result["db_error"] = db_error
            result["warning"] = (
                "the correction was saved to the output file, but the orders "
                "database could not be updated: " + db_error
            )
        return result

    # ------------------------------------------------------------------
    # Row editor: Order ID + Name + Address in one save
    # ------------------------------------------------------------------
    #: The fields the Orders row editor may rewrite (and their CSV columns).
    _EDIT_FIELDS = ("order_id", "name", "address")

    def apply_order_edit(
        self,
        internal_id: Any,
        order_id: Any = None,
        name: Any = None,
        address: Any = None,
        match_order_id: Any = None,
        match_status: Any = None,
    ) -> Dict[str, Any]:
        """Save the row editor's Order ID / Name / Address in one atomic rewrite.

        The Orders table's ``...`` action opens one editor for all three fields,
        so a save must land as a single read-modify-write of
        ``output.default_file`` — never as three separate rewrites that a
        concurrent refresh could interleave with.

        ``None`` means "leave this field alone" (the UI always sends all three,
        so an untouched field simply matches its stored value).  An empty
        **name** or **address** clears the field; an empty **order id** is
        refused (delete the row instead).

        ``match_order_id`` pins the edit to one row of a multi-order chat, and
        ``match_status`` pins a row that has no order id (``FAILED`` / a name or
        address fallback).  A chat whose rows cannot be told apart is refused
        rather than rewritten as a block.

        The row's **timestamp is preserved**: bumping it would make
        ``_collapse_repeated_rows`` treat the edited row as the chat's newest
        scan and hide its siblings (the multi-order rows of the same chat).

        Returns ``{"ok", "error"?, "changed", "fields", "internal_id",
        "order_id", "orders"}`` — ``orders`` is the refreshed row list so the
        table can re-render without a second round-trip.
        """
        iid = str(internal_id or "").strip()

        def _fail(error: str) -> Dict[str, Any]:
            return {"ok": False, "error": error, "changed": 0, "fields": [],
                    "internal_id": iid, "order_id": "", "orders": self.get_orders()}

        if not iid:
            return _fail("internal_id is required")
        # A row edit is a read-modify-write of the live output file; a run that
        # is appending rows would lose them, so refuse exactly like Delete.
        if self._running.is_set():
            return _fail("a run is in progress - stop it before editing orders")

        path = self._output_file()
        if not os.path.isfile(path):
            return _fail("the output file does not exist")

        chat_rows = [
            row for row in self._read_output_rows(path)
            if str(row.get("internal_id") or "").strip() == iid
        ]
        if not chat_rows:
            return _fail(f"chat {iid} is not in the output file")

        pin_id = str(match_order_id or "").strip()
        pin_status = str(match_status or "").strip().upper()
        if pin_id:
            targets = [r for r in chat_rows
                       if str(r.get("order_id") or "").strip() == pin_id]
            if not targets:
                # The table may show a value from the SQLite mirror while the
                # file still carries the old scan (a reprocess restored it with
                # an older timestamp).  Translate that value back to the
                # mirror's original pin instead of guessing when the chat has
                # one row — a genuinely stale pin must still be refused.
                mirrored_pin = next(
                    (
                        str(edit[1]).strip() for edit in self._order_edits()
                        if str(edit[0]).strip() == iid
                        and str(edit[3]).strip() == pin_id
                        and any(
                            str(row.get("order_id") or "").strip()
                            == str(edit[1]).strip()
                            for row in chat_rows
                        )
                    ),
                    "",
                )
                if mirrored_pin:
                    targets = [
                        row for row in chat_rows
                        if str(row.get("order_id") or "").strip() == mirrored_pin
                    ]
        elif pin_status:
            targets = [r for r in chat_rows
                       if str(r.get("status") or "").strip().upper() == pin_status]
        elif len(chat_rows) == 1:
            targets = chat_rows
        else:
            return _fail(
                f"chat {iid} holds {len(chat_rows)} rows - pick the row first"
            )
        if not targets:
            return _fail("that row is no longer in the output file")
        if len(targets) > 1:
            return _fail(
                f"chat {iid} holds {len(targets)} identical rows - "
                "one edit would hit all of them"
            )

        target = targets[0]
        old_values = {
            "order_id": str(target.get("order_id") or "").strip(),
            "name": str(target.get("name") or "").strip(),
            "address": str(target.get("address") or "").strip(),
        }
        old_status = str(target.get("status") or "").strip().upper()

        # ---- validate / normalise every field the caller actually sent ----
        # Name and address are parsed first: a row that carries no order id
        # (FAILED / a fallback) may legitimately be filled with a name or an
        # address on its own, so the id check needs to know whether either was
        # supplied.
        wanted: Dict[str, str] = {}
        if name is not None:
            # Trim only the ends: an internal double space may be meaningful
            # (two given names, a spelling the seller wants kept verbatim).
            value = str(name or "").strip()
            if len(value) > 120:
                return _fail("the name is too long (120 characters max)")
            wanted["name"] = value

        if address is not None:
            raw = str(address or "").replace("\r\n", "\n").replace("\r", "\n")
            # CSV keeps one line per row, so a newline becomes the stored "|"
            # separator.  Everything else - commas, spaces, blank lines - is
            # kept exactly as typed; only the ends of the address are trimmed.
            value = raw.strip().replace("\n", "|")
            if len(value) > 600:
                return _fail("the address is too long (600 characters max)")
            wanted["address"] = value

        if order_id is not None:
            value = str(order_id or "").strip()
            if value.upper().startswith("TRUNC:"):
                digits = re.sub(r"[\s-]", "", value[6:])
                if not digits.isdigit():
                    return _fail("a cropped id is TRUNC: followed by digits only")
                wanted["order_id"] = f"TRUNC:{digits}"
            elif value:
                value = re.sub(r"[\s-]", "", value.lstrip("#"))
                if not value.isdigit():
                    return _fail("an order id is digits only")
                if not 4 <= len(value) <= 32:
                    return _fail(
                        f"'{value}' does not look like an order id "
                        "(4 to 32 digits)"
                    )
                wanted["order_id"] = value
            elif old_values["order_id"] or not any(
                wanted.get(field) for field in ("name", "address")
            ):
                # Clearing a real id would lose the order; an id-less row with
                # nothing else to save has nothing to write.
                return _fail(
                    "the order id cannot be empty - delete the row instead"
                )

        if not wanted:
            return _fail("nothing to save")

        changed = {
            key: value for key, value in wanted.items()
            if value != old_values.get(key, "")
        }
        if not changed:
            # Nothing differs: report success without touching the file (and
            # without bumping any timestamp).
            return {"ok": True, "changed": 0, "fields": [], "internal_id": iid,
                    "order_id": old_values["order_id"], "orders": self.get_orders()}

        # The plain ``id,value`` layout holds ONE value per chat: a name or an
        # address cannot sit next to an order id there.  Say so instead of
        # silently dropping the edit.
        if not path.lower().endswith(".csv") and old_values["order_id"] and (
            "name" in changed or "address" in changed
        ):
            return _fail(
                "this output file keeps one value per chat, so a name or "
                "address cannot be stored next to an order id - point "
                "output.default_file at orders.csv to keep both"
            )

        # ---- status follows the new data ----
        new_status = old_status or ("OK" if old_values["order_id"] else "")
        if "order_id" in changed:
            new_status = "OK"
        elif new_status == "FAILED":
            if changed.get("name"):
                new_status = "FALLBACK_NAME"
            elif changed.get("address"):
                new_status = "FALLBACK_ADDRESS"

        final_values = dict(old_values)
        final_values.update(changed)

        # The SQLite mirror is written **before** the CSV: the row editor's
        # promise is that the value survives the next reprocess, and a DB that
        # cannot store it must fail the save instead of looking successful.
        # The file rewrite follows; if that fails, the mirror row is removed
        # again so the table never shows a value the file does not have.
        try:
            used_pin, used_status = self._save_order_edit(
                iid, old_values["order_id"], old_status, final_values, new_status
            )
        except OrderStoreError as exc:
            return _fail(
                "could not save the edit to the orders database: " + str(exc)
            )

        try:
            with self._orders_lock:
                written = self._update_row_fields(
                    path,
                    iid,
                    old_values["order_id"],
                    old_status,
                    new_values=changed,
                    new_status=new_status,
                )
        except Exception as exc:
            self._forget_order_edit(iid, used_pin, used_status)
            self.logger.warning(
                "event=order_edit_failed internal_id=%s error=%s", iid, exc
            )
            return _fail(str(exc))
        if not written:
            self._forget_order_edit(iid, used_pin, used_status)
            return _fail("that row is no longer in the output file")

        # The seller's plain Notepad list carries the order id too - keep the
        # two files in step when the id changed.  A failure here is logged but
        # never invalidates the edit that was just saved.
        if "order_id" in changed:
            notepad_path = self._notepad_output_file()
            if notepad_path and os.path.isfile(notepad_path):
                try:
                    notepad_mode = str(
                        (self.config.get("output", {}) or {}).get("notepad_mode")
                        or "append"
                    )
                    apply_corrections(
                        notepad_path,
                        {iid: changed["order_id"]},
                        output_format=None,
                        config=self.config,
                        matches={iid: old_values["order_id"]}
                        if old_values["order_id"] else None,
                        notepad_mode=notepad_mode,
                    )
                except Exception as exc:
                    self.logger.warning(
                        "event=order_edit_notepad_failed internal_id=%s error=%s",
                        iid, exc,
                    )

        # Required audit trail (logs/ordercart.log, INFO, source=ui).
        self.logger.info(
            "event=order_edit internal_id=%s order_id=%s fields=%s source=ui",
            iid, changed.get("order_id", old_values["order_id"]),
            ",".join(sorted(changed)),
        )

        return {
            "ok": True,
            "changed": len(changed),
            "fields": sorted(changed),
            "internal_id": iid,
            "order_id": changed.get("order_id", old_values["order_id"]),
            "orders": self.get_orders(),
        }

    def _write_order_row_record(self, record: Dict[str, str]) -> None:
        """Upsert one seller-edited row into ``order_rows`` (one transaction)."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            con = self._connect_order_db(write=True)
            try:
                with con:
                    con.execute(self._ORDER_ROWS_DDL)
                    con.execute(
                        "INSERT OR REPLACE INTO order_rows "
                        "(row_key, internal_id, order_id, name, address, status, "
                        " timestamp, edited_by_user, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
                        (
                            record["row_key"], record["internal_id"],
                            record["order_id"], record["name"],
                            record["address"], record["status"],
                            record.get("timestamp", ""), now,
                        ),
                    )
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            self.logger.warning(
                "event=order_row_db_failed row_key=%s error=%s",
                record.get("row_key", ""), exc,
            )
            raise OrderStoreError(str(exc)) from exc

    def save_order_row(self, row_key: Any, values: Any) -> Dict[str, Any]:
        """Save any cell/row of the Orders table, keyed by its display row ID.

        This is the bridge call used by *all* three editors (single Order ID,
        single Name/Address and the full row panel).  The SQLite ``order_rows``
        record is written first and is authoritative: ``edited_by_user`` is set
        and ``updated_at`` bumped, and :meth:`get_orders` replays the record over
        the file row after every collapse — so a reprocess appends its fresh
        scan underneath without ever taking the seller's value back.

        Unlike the older ``apply_correction`` / ``apply_order_edit`` paths this
        method does **not** refuse a row because it is a collapsed multi-order
        chat, has no Order ID or carries a `MULTI:` review chip.  For such a row
        the SQLite record is the whole save; the ambiguous output file is left
        alone instead of guessing which of its rows the seller meant.  For a
        normal row the output file is updated too, so exports stay in step.
        """
        key = str(row_key or "").strip()

        def _fail(error: str) -> Dict[str, Any]:
            return {
                "ok": False, "error": error, "changed": 0, "row_key": key,
                "orders": self.get_orders(),
            }

        if not key:
            return _fail("this row has no row id - reload the Orders table")
        if self._running.is_set():
            return _fail("a run is in progress — stop it before editing orders")

        current_rows = self.get_orders()
        current = next(
            (row for row in current_rows
             if str(row.get("row_key") or "").strip() == key),
            None,
        )
        if not current:
            return _fail("that row is no longer in the Orders table")

        incoming = values if isinstance(values, dict) else {}
        editable = ("order_id", "name", "address", "status")
        fields: Dict[str, str] = {}
        for field in editable:
            if field in incoming:
                fields[field] = str(incoming.get(field) or "").strip()
        if not fields:
            return {
                "ok": True, "changed": 0, "fields": [], "row_key": key,
                "orders": current_rows,
            }

        # An address pasted into the row panel can carry real line breaks; the
        # output file keeps one line per row, so store the same "|" separator
        # the older editor writes (see ``apply_order_edit``).
        if "address" in fields:
            raw = str(fields["address"]).replace("\r\n", "\n").replace("\r", "\n")
            fields["address"] = raw.strip().replace("\n", "|")

        if (
            "order_id" in fields
            and not fields["order_id"]
            and str(current.get("order_id") or "").strip()
        ):
            return _fail(
                "the order id cannot be empty - delete the row instead"
            )

        iid = str(current.get("internal_id") or "").strip()
        old_order_id = str(current.get("order_id") or "")
        old_status = str(current.get("status") or "").strip().upper()
        final = {
            field: fields.get(field, str(current.get(field) or "").strip())
            for field in editable
        }
        # Only cells that actually differ are written: re-saving an unchanged
        # row must not bump the record or rewrite the file.
        changed_fields = {
            field: value for field, value in final.items()
            if value != str(current.get(field) or "").strip()
        }

        # ---- status follows the new data (same rules as apply_order_edit) ----
        new_status = (
            str(fields.get("status") or "").strip().upper()
            or old_status
            or ("OK" if str(current.get("order_id") or "").strip() else "")
        )
        if "order_id" in changed_fields:
            new_status = "OK"
        elif new_status == "FAILED":
            if changed_fields.get("name"):
                new_status = "FALLBACK_NAME"
            elif changed_fields.get("address"):
                new_status = "FALLBACK_ADDRESS"
        if new_status.upper() != old_status:
            changed_fields["status"] = new_status
        else:
            # A blank/derived status that resolves back to the current one is
            # not a change, even if the raw draft differed.
            changed_fields.pop("status", None)
        final["status"] = new_status

        if not changed_fields:
            return {
                "ok": True, "changed": 0, "fields": [], "row_key": key,
                "orders": current_rows,
            }

        path = self._output_file()
        if (
            not str(path).lower().endswith(".csv")
            and str(current.get("order_id") or "").strip()
            and ("name" in changed_fields or "address" in changed_fields)
        ):
            return _fail(
                "this output file keeps one value per chat, so a name or "
                "address cannot be stored next to an order id - point "
                "output.default_file at orders.csv to keep both"
            )

        record = {
            "row_key": key,
            "internal_id": iid,
            "order_id": final["order_id"],
            "name": final["name"],
            "address": final["address"],
            "status": final["status"],
            "timestamp": str(current.get("timestamp") or ""),
        }
        try:
            self._write_order_row_record(record)
        except OrderStoreError as exc:
            return _fail("could not save the edit to the orders database: " + str(exc))

        # Keep the output file in step when the table row names exactly one
        # file row.  A collapsed MULTI row stands for several orders; writing
        # one value there would merge them, so only the SQLite record changes.
        warning = ""
        is_multi = (
            str(current.get("review_reason") or "").upper().startswith("MULTI:")
            or (bool(current.get("ambiguous")) and not current.get("order_id"))
        )
        file_fields = {
            k: v for k, v in changed_fields.items() if k != "status"
        }
        file_status = changed_fields.get("status", "")
        if (
            not is_multi
            and (file_fields or file_status)
            and os.path.isfile(path)
        ):
            try:
                with self._orders_lock:
                    written = self._update_row_fields(
                        path, iid, old_order_id, old_status,
                        file_fields, file_status,
                    )
                if not written:
                    warning = (
                        "saved in SQLite, but the output file row was not found"
                    )
            except Exception as exc:
                warning = (
                    "saved in SQLite, but the output file could not be updated: "
                    + str(exc)
                )
                self.logger.warning(
                    "event=order_row_file_failed row_key=%s error=%s", key, exc
                )

        # The seller's plain Notepad list carries the order id too - keep the
        # two files in step when the id changed.  A failure here is logged but
        # never invalidates the edit that was just saved.
        if "order_id" in changed_fields and not is_multi:
            notepad_path = self._notepad_output_file()
            if notepad_path and os.path.isfile(notepad_path):
                try:
                    notepad_mode = str(
                        (self.config.get("output", {}) or {}).get("notepad_mode")
                        or "append"
                    )
                    apply_corrections(
                        notepad_path,
                        {iid: changed_fields["order_id"]},
                        output_format=None,
                        config=self.config,
                        matches={iid: old_order_id} if old_order_id else None,
                        notepad_mode=notepad_mode,
                    )
                except Exception as exc:
                    self.logger.warning(
                        "event=order_row_notepad_failed internal_id=%s error=%s",
                        iid, exc,
                    )

        self.logger.info(
            "event=order_row_saved row_key=%s internal_id=%s fields=%s source=ui",
            key, iid, ",".join(sorted(changed_fields)),
        )
        result: Dict[str, Any] = {
            "ok": True,
            "changed": len(changed_fields),
            "fields": sorted(changed_fields),
            "row_key": key,
            "internal_id": iid,
            "orders": self.get_orders(),
        }
        if warning:
            result["warning"] = warning
        return result

    @staticmethod
    def _update_row_fields(
        path: str,
        internal_id: str,
        order_id: str,
        status: str,
        new_values: Dict[str, str],
        new_status: str = "",
    ) -> int:
        """Rewrite one row's fields in ``path``.  Returns how many rows changed.

        The row is pinned by ``(internal_id, order_id)`` — or by
        ``(internal_id, status)`` when it carries no order id.  A CSV file is
        rewritten field by field (the header decides the columns, so a comma in
        an address cannot shift a row); the plain ``id,value`` layout is
        re-encoded (``NAME:`` / ``ADDR:`` / ``TRUNC:``).  The write is atomic:
        ``.tmp`` first, then replace, so a crash never leaves half a file.
        """
        fields = tuple(new_values or {})
        if not fields and not new_status:
            return 0

        def _hit(row_iid: str, row_oid: str, row_status: str) -> bool:
            if row_iid != internal_id:
                return False
            if order_id:
                return row_oid == order_id
            return row_status.strip().upper() == status.strip().upper()

        if str(path).lower().endswith(".csv"):
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                header = list(reader.fieldnames or [])
                rows = list(reader)
            if not header:
                raise ValueError("the output file has no header row")
            missing = [field for field in fields if field not in header]
            if missing:
                raise ValueError(
                    "this output file has no column for " + ", ".join(missing)
                )

            changed = 0
            for row in rows:
                if not _hit(
                    str(row.get("internal_id") or "").strip(),
                    str(row.get("order_id") or "").strip(),
                    str(row.get("status") or "").strip(),
                ):
                    continue
                for field in fields:
                    row[field] = new_values[field]
                if new_status:
                    row["status"] = new_status
                if "source" in header:
                    row["source"] = "manual"
                changed += 1

            if changed:
                tmp_path = f"{path}.tmp"
                with open(tmp_path, "w", encoding="utf-8", newline="") as fh:
                    writer = csv.DictWriter(fh, fieldnames=header,
                                            extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(rows)
                os.replace(tmp_path, path)
            return changed

        # ---- plain ``internal_id,value`` layout ----
        def _decode(value: str) -> tuple:
            text = value.strip()
            upper = text.upper()
            if upper == "FAILED":
                return "FAILED", "", "", ""
            if upper.startswith("TRUNC:"):
                return "TRUNC", text, "", ""
            if upper.startswith("NAME:"):
                return "FALLBACK_NAME", "", text[5:].strip(), ""
            if upper.startswith("ADDR:"):
                return "FALLBACK_ADDRESS", "", "", text[5:].strip()
            return "OK", text, "", ""

        def _encode(row_oid: str, row_name: str, row_addr: str,
                    row_status: str) -> str:
            if row_status == "FAILED":
                return "FAILED"
            if row_oid:
                return row_oid
            if row_name:
                return f"NAME:{row_name}"
            if row_addr:
                return f"ADDR:{row_addr}"
            return "FAILED"

        with open(path, "r", encoding="utf-8-sig") as fh:
            lines = [line.rstrip("\n") for line in fh]

        changed = 0
        out_lines: list = []
        for line in lines:
            stripped = line.strip()
            sep = "," if "," in stripped else ("\t" if "\t" in stripped else "")
            if not sep:
                out_lines.append(line)
                continue
            head, _, value = stripped.partition(sep)
            row_status, row_oid, row_name, row_addr = _decode(value)
            if not _hit(head.strip(), row_oid, row_status):
                out_lines.append(line)
                continue
            row_oid = new_values.get("order_id", row_oid)
            row_name = new_values.get("name", row_name)
            row_addr = new_values.get("address", row_addr)
            final_status = new_status or row_status
            out_lines.append(
                f"{head.strip()}{sep}{_encode(row_oid, row_name, row_addr, final_status)}"
            )
            changed += 1

        if changed:
            tmp_path = f"{path}.tmp"
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(out_lines) + "\n")
            os.replace(tmp_path, path)
        return changed

    def delete_order(
        self, internal_id: Any, order_id: Any = "", status: Any = ""
    ) -> Dict[str, Any]:
        """Remove **one** order row from the output file (Orders → Delete).

        The seller selects a row in the Orders table and asks for it to go: a
        duplicate, or an order that belongs to a different chat.  The row is
        dropped from ``output.default_file`` (``orders.csv``) and nothing else
        is touched — the master list keeps its line, and the resume state is
        left alone (the chat still counts as processed; tick **Reprocess** to
        scan it again).  A matching ``order_edits`` override and the row-keyed
        ``order_rows`` record are removed too, so a Reprocess cannot resurrect
        the deleted row's manual values.

        ``order_id`` pins the deletion to the exact row the seller is looking
        at, because one internal id can carry several orders.  A row that has
        **no** order id (``FAILED`` / a name or address fallback) is pinned by
        ``status`` instead — otherwise deleting the stale ``FAILED`` row of
        chat 1935 would take the chat's extracted order id with it.  Every row
        of that internal id only goes when both are empty.

        Returns ``{"ok", "error"?, "deleted", "internal_id", "order_id",
        "orders"}`` where ``orders`` is the refreshed list.
        """
        iid = str(internal_id or "").strip()
        oid = str(order_id or "").strip()
        st = str(status or "").strip().upper()

        def _fail(error: str) -> Dict[str, Any]:
            return {"ok": False, "error": error, "deleted": 0,
                    "internal_id": iid, "order_id": oid,
                    "orders": self.get_orders()}

        if self._running.is_set():
            return _fail("a run is in progress — stop it before deleting")
        if not iid:
            return _fail("no row selected")

        path = self._output_file()
        if not os.path.isfile(path):
            return _fail("the output file does not exist")

        try:
            with self._orders_lock:
                removed = self._delete_from_output(path, iid, oid, st)
        except Exception as exc:
            self.logger.warning("event=order_delete_failed internal_id=%s error=%s",
                                iid, exc)
            return _fail(str(exc))

        if not removed:
            return _fail("that row is not in the output file")

        # Drop the SQLite override too, or a later Reprocess can replay the
        # deleted row's manual values over the fresh scan.
        db_error = self._delete_order_edit_mirrors([(iid, oid, st)])
        rows_error = self._delete_saved_order_rows([(iid, oid, st)])
        if rows_error:
            db_error = (db_error + "; " + rows_error) if db_error else rows_error

        # Required audit trail (logs/ordercart.log, INFO, source=ui).
        self.logger.info(
            "event=order_deleted internal_id=%s order_id=%s rows=%d source=ui"
            " status=%s",
            iid, oid or "*", removed, st or "*",
        )
        result: Dict[str, Any] = {
            "ok": True,
            "deleted": removed,
            "internal_id": iid,
            "order_id": oid,
            "orders": self.get_orders(),
        }
        if db_error:
            result["db_error"] = db_error
            result["warning"] = (
                "the row was deleted from the output file, but its saved edit "
                "could not be cleared from the orders database: " + db_error
            )
        return result

    def delete_orders(self, items: Any) -> Dict[str, Any]:
        """Remove **several** order rows in one rewrite (Orders → Delete).

        The seller ticks rows in the Orders table (or the header checkbox to
        tick every visible one) and presses Delete.  ``items`` is a list of
        ``{"internal_id", "order_id", "status"}`` dicts or ``(internal_id,
        order_id[, status])`` pairs; an empty ``order_id`` **with** a status
        deletes only that kind of row (a stale ``FAILED`` row never takes the
        chat's extracted order with it), and both empty means *every* row of
        that internal id.

        One pass over ``output.default_file`` drops all of them together, so a
        fifty-row cleanup is a single atomic rewrite instead of fifty.  The
        master list keeps its lines and the resume state is left alone — tick
        **Reprocess** to scan the chats again.  Matching ``order_edits``
        overrides and row-keyed ``order_rows`` records are removed in the same
        pass so a re-scan cannot resurrect the deleted rows.

        Returns ``{"ok", "error"?, "deleted", "pairs", "orders"}``.
        """
        pairs: List[tuple] = []
        for item in items or []:
            if isinstance(item, dict):
                # The UI's row state is camelCase; the bridge speaks snake_case.
                # Accept both so a stale app.js can never make the bulk delete
                # answer "no rows selected" and silently delete nothing.
                iid = str(
                    item.get("internal_id") or item.get("internalId") or ""
                ).strip()
                oid = str(
                    item.get("order_id") or item.get("orderId") or ""
                ).strip()
                st = str(item.get("status") or "").strip().upper()
            elif isinstance(item, (list, tuple)) and item:
                iid = str(item[0] or "").strip()
                oid = str(item[1] or "").strip() if len(item) > 1 else ""
                st = str(item[2] or "").strip().upper() if len(item) > 2 else ""
            else:
                continue
            if iid:
                pairs.append((iid, oid, st))

        def _fail(error: str) -> Dict[str, Any]:
            return {"ok": False, "error": error, "deleted": 0, "pairs": len(pairs),
                    "orders": self.get_orders()}

        if self._running.is_set():
            return _fail("a run is in progress — stop it before deleting")
        if not pairs:
            return _fail("no rows selected")

        path = self._output_file()
        if not os.path.isfile(path):
            return _fail("the output file does not exist")

        try:
            with self._orders_lock:
                removed = self._delete_many(path, pairs)
        except Exception as exc:
            self.logger.warning("event=order_delete_failed pairs=%d error=%s",
                                len(pairs), exc)
            return _fail(str(exc))

        if not removed:
            return _fail("those rows are not in the output file")

        # One pass over the SQLite overrides as well: a deleted row must not
        # come back through get_orders() after the next scan.
        db_error = self._delete_order_edit_mirrors(pairs)
        rows_error = self._delete_saved_order_rows(pairs)
        if rows_error:
            db_error = (db_error + "; " + rows_error) if db_error else rows_error

        # Required audit trail (logs/ordercart.log, INFO, source=ui).
        self.logger.info(
            "event=orders_deleted rows=%d selected=%d source=ui ids=%s",
            removed, len(pairs),
            ",".join(
                f"{iid}/{oid or st or '*'}" for iid, oid, st in pairs[:20]
            ),
        )
        result: Dict[str, Any] = {
            "ok": True,
            "deleted": removed,
            "pairs": len(pairs),
            "orders": self.get_orders(),
        }
        if db_error:
            result["db_error"] = db_error
            result["warning"] = (
                "the rows were deleted from the output file, but their saved "
                "edits could not be cleared from the orders database: "
                + db_error
            )
        return result

    def delete_orders_by_date(
        self, dates: Any, mode: Any = "last"
    ) -> Dict[str, Any]:
        """Remove every order row that belongs to one of ``dates``.

        The Orders view's date filter shows the dates the seller can see, so
        Delete can act on that selection directly.  ``dates`` is a list (or a
        single string) of ``YYYY-MM-DD`` values.  ``mode`` picks the same date
        the filter used:

        * ``"last"`` (default) — the chat's latest scan from the state DB,
          falling back to the row's own timestamp;
        * ``"order"`` — the row's own ``timestamp`` column.

        Only the day part is compared, exactly as the UI does
        (``timestamp[:10]``), so no timezone conversion and no midnight
        boundary can move a row to the neighbouring day.  All matching rows
        are removed in **one** atomic rewrite, and their ``order_edits``
        overrides and row-keyed ``order_rows`` records go with them so a
        Reprocess cannot resurrect them.
        """
        def _fail(error: str) -> Dict[str, Any]:
            return {"ok": False, "error": error, "deleted": 0,
                    "dates": [], "orders": self.get_orders()}

        if self._running.is_set():
            return _fail("a run is in progress — stop it before deleting")

        raw_dates = dates if isinstance(dates, (list, tuple, set)) else [dates]
        wanted: Set[str] = set()
        for value in raw_dates:
            text = str(value or "").strip()
            if not text or text == "__all__":
                continue
            try:
                day = datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                return _fail(f"'{text}' is not a date (YYYY-MM-DD)")
            wanted.add(day)
        if not wanted:
            return _fail("pick at least one date to delete")

        path = self._output_file()
        if not os.path.isfile(path):
            return _fail("the output file does not exist")

        by_order = str(mode or "").strip().lower() in (
            "order", "row", "timestamp", "scan"
        )
        last_scanned = {} if by_order else self._last_scanned_map()

        pairs: List[tuple] = []
        seen: Set[tuple] = set()
        for row in self._read_output_rows(path):
            iid = str(row.get("internal_id") or "").strip()
            if not iid:
                continue
            stamp = (
                str(row.get("timestamp") or "")
                if by_order
                else str(last_scanned.get(iid) or row.get("timestamp") or "")
            )
            if stamp.strip()[:10] not in wanted:
                continue
            pair = (
                iid,
                str(row.get("order_id") or "").strip(),
                str(row.get("status") or "").strip().upper(),
            )
            if pair not in seen:
                seen.add(pair)
                pairs.append(pair)

        if not pairs:
            return _fail(
                "no orders from " + ", ".join(sorted(wanted))
            )

        try:
            with self._orders_lock:
                removed = self._delete_many(path, pairs)
        except Exception as exc:
            self.logger.warning(
                "event=order_delete_by_date_failed dates=%s error=%s",
                ",".join(sorted(wanted)), exc,
            )
            return _fail(str(exc))
        if not removed:
            return _fail(
                "no orders from " + ", ".join(sorted(wanted))
            )

        db_error = self._delete_order_edit_mirrors(pairs)
        rows_error = self._delete_saved_order_rows(pairs)
        if rows_error:
            db_error = (db_error + "; " + rows_error) if db_error else rows_error

        self.logger.info(
            "event=orders_deleted_by_date dates=%s mode=%s rows=%d source=ui",
            ",".join(sorted(wanted)), "order" if by_order else "last", removed,
        )
        result: Dict[str, Any] = {
            "ok": True,
            "deleted": removed,
            "dates": sorted(wanted),
            "mode": "order" if by_order else "last",
            "orders": self.get_orders(),
        }
        if db_error:
            result["db_error"] = db_error
            result["warning"] = (
                "the rows were deleted from the output file, but their saved "
                "edits could not be cleared from the orders database: "
                + db_error
            )
        return result

    @staticmethod
    def _delete_from_output(
        path: str, internal_id: str, order_id: str, status: str = ""
    ) -> int:
        """Drop the matching row(s) from ``path``.  Returns how many went."""
        return Api._delete_many(path, [(internal_id, order_id, status)])

    @staticmethod
    def _delete_many(path: str, pairs: List[tuple]) -> int:
        """Drop every row matching one of ``pairs``.  Returns how many went.

        A pair is ``(internal_id, order_id[, status])``.  A non-empty
        ``order_id`` pins one row of a multi-order chat.  A row that carries
        **no** order id (``FAILED`` / a name or address fallback) is pinned by
        its status instead: ticking the stale ``FAILED`` row of chat 1935 must
        never delete the chat's extracted order id.  Only a pair with neither
        an order id nor a status means "every row of that internal id".

        A CSV file is rewritten field by field (the header decides the
        columns), so a comma inside an address can never shift a row.  Any
        other output layout (the plain ``id,value`` list) is filtered line by
        line.  The rewrite is atomic: ``.tmp`` first, then replace.
        """
        # (internal_id, order_id-or-empty, status-or-empty)
        wanted = []
        for pair in pairs or []:
            if not pair:
                continue
            iid = str(pair[0] or "").strip()
            oid = str(pair[1] or "").strip() if len(pair) > 1 else ""
            want_status = (
                str(pair[2] or "").strip().upper() if len(pair) > 2 else ""
            )
            if iid:
                wanted.append((iid, oid, want_status))
        if not wanted:
            return 0

        def _hit(internal_id: str, order_id: str, status: str = "") -> bool:
            for iid, oid, want_status in wanted:
                if internal_id != iid:
                    continue
                if oid:
                    if oid == order_id:
                        return True
                    continue
                if want_status:
                    if status.strip().upper() == want_status:
                        return True
                    continue
                return True     # no id and no status: every row of the chat
            return False

        if str(path).lower().endswith(".csv"):
            # utf-8-sig: a CSV saved by Notepad/Excel may carry a BOM, and a
            # plain utf-8 read turns the first header into "\ufeffinternal_id"
            # so every row lookup answers None and the delete silently misses.
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                fields = list(reader.fieldnames or [])
                rows = list(reader)
            if not fields:
                raise ValueError("the output file has no header row")

            kept = [
                row for row in rows
                if not _hit(
                    str(row.get("internal_id") or "").strip(),
                    str(row.get("order_id") or "").strip(),
                    str(row.get("status") or "").strip(),
                )
            ]
            removed = len(rows) - len(kept)
            if not removed:
                return 0
            tmp_path = f"{path}.tmp"
            with open(tmp_path, "w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=fields)
                writer.writeheader()
                writer.writerows(kept)
            os.replace(tmp_path, path)
            return removed

        with open(path, "r", encoding="utf-8-sig") as fh:
            lines = [line.rstrip("\n") for line in fh]

        def _line_status(value: str) -> str:
            """The status a Notepad ``id,value`` line stands for."""
            text = value.strip()
            upper = text.upper()
            if upper == "FAILED":
                return "FAILED"
            if upper.startswith("TRUNC:"):
                return "TRUNC"
            if upper.startswith("NAME:"):
                return "FALLBACK_NAME"
            if upper.startswith("ADDR:"):
                return "FALLBACK_ADDRESS"
            return "OK"

        kept_lines: List[str] = []
        removed = 0
        for line in lines:
            stripped = line.strip()
            hit = False
            for sep in (",", "\t"):
                if sep not in stripped:
                    continue
                parts = stripped.split(sep)
                value = parts[1].strip() if len(parts) > 1 else ""
                if _hit(parts[0].strip(), value, _line_status(value)):
                    hit = True
                    break
                break
            if hit:
                removed += 1
            else:
                kept_lines.append(line)
        if not removed:
            return 0
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            for line in kept_lines:
                fh.write(line + "\n")
        os.replace(tmp_path, path)
        return removed

    def export_orders(self) -> Dict[str, Any]:
        """Open the folder that contains the output file in Explorer."""
        folder = os.path.dirname(self._output_file()) or self.data_dir
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)  # type: ignore[attr-defined]
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "folder": folder}

    # ------------------------------------------------------------------
    # Export / clipboard (Orders view)
    # ------------------------------------------------------------------
    #: The columns an export carries — id, order id, name and address.
    #: No timestamp: the seller works with the order, not with the clock.
    #: ``account`` names the WhatsApp account the row was scanned from, so a
    #: multi-account seller can tell the exports apart.
    _EXPORT_COLUMNS = ("internal_id", "order_id", "name", "address",
                       "status", "source", "confidence", "account")

    #: The column titles the seller sees in the exported files.
    _EXPORT_HEADERS = {
        "internal_id": "Internal ID",
        "order_id": "Order ID",
        "name": "Name",
        "address": "Address",
        "status": "Status",
        "source": "Source",
        "confidence": "Confidence",
        "account": "Account",
    }

    #: Column widths (characters) of the Excel export, one per export column.
    _XLSX_WIDTHS = (12, 24, 20, 60, 16, 10, 12, 14)

    @staticmethod
    def _xlsx_escape(value: Any) -> str:
        """XML-escape a cell value and drop the characters XML 1.0 forbids."""
        text = str(value if value is not None else "")
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        return (
            text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )

    def _export_dir(self) -> str:
        """Folder the exported files are written to."""
        base = os.path.dirname(self._output_file()) or self.data_dir
        return os.path.join(base, "exports")

    def _selected_notepad_rows(self, dates: List[str], mode: str) -> Dict[str, list]:
        """Build the rows matching the selected dates for a positional export.

        ``ALL_DATES`` keeps every row and puts them all in one group, so the
        positional writer sees the whole file as one master list.

        The rows come through the same pipeline as :meth:`get_orders` (without
        calling it, so the export never loads the whole table): the Notepad
        encoding is decoded, repeated scans collapse to the chat's latest scan,
        stale ``FAILED`` rows drop, and the SQLite ``order_edits`` /
        ``order_rows``
        overlays apply.  ``mode="last"`` then dates each chat by its latest
        scan, so a chat rescanned on a newer date leaves an older date's export
        instead of falling back to the file's original timestamp.
        """
        selected = set(dates)
        all_dates = ALL_DATES in selected
        scan_dates = (
            self._last_scanned_map()
            if all_dates or mode == "last" else {}
        )
        path = self._output_file()
        groups: Dict[str, list] = {date: [] for date in dates}
        if not os.path.isfile(path):
            return groups

        rows = self._read_output_rows(path)
        rows = self._apply_order_edits(rows)
        rows = self._drop_stale_failed_rows(self._collapse_repeated_rows(rows))
        rows = self._collapse_crop_rows(rows)
        rows = self._collapse_multi_order_rows(rows)
        rows = self._apply_saved_order_rows(rows)

        for row in rows:
            internal_id = str(row.get("internal_id") or "").strip()
            timestamp = str(row.get("timestamp") or "").strip()
            row_date = (timestamp[:10] if mode == "order" else
                        str(scan_dates.get(internal_id) or timestamp)[:10])
            if not all_dates and row_date not in selected:
                continue
            clean = {key: str(row.get(key) or "").strip()
                     for key in self._ORDER_COLUMNS}
            clean["last_scanned"] = scan_dates.get(internal_id, "")
            groups[ALL_DATES if all_dates else row_date].append(clean)
        return groups

    def _selected_notepad_lines(
        self, rows: list, account: Any = None, id_range: Any = None,
    ) -> List[str]:
        """Place each selected value on the line of its own internal id.

        The seller reads the exported file in Notepad++, whose gutter numbers
        the lines for them: line ``12328`` must carry chat ``12328``'s value
        and nothing else.  So the list is padded with *completely empty*
        lines above the first id and across every skipped id - no id, no
        spaces, no numbering is ever written into the text itself.

        Only ``rows`` (already filtered to the selected dates) contribute a
        value; a chat from another date is never read here, so its line
        stays blank.  An ``account`` / ``id_range`` filter narrows which
        rows contribute a value the *same* way: an id outside the filter
        keeps its positional skeleton (the line is still there, the padding
        still reaches the highest id) but its line stays blank, exactly like
        a skipped id.  The list is never truncated to the filtered span.
        """
        grouped: Dict[str, list] = {}
        for row in rows:
            internal_id = str(row.get("internal_id") or "").strip()
            if internal_id:
                grouped.setdefault(internal_id, []).append(row)

        # The positional skeleton is built from **every** id on the selected
        # date, before any account / id-range filter: an id excluded by the
        # filter keeps its line (blank), so Notepad++'s gutter still numbers
        # the list 1-to-1 and the filter never truncates it.
        numeric = {
            internal_id: int(internal_id)
            for internal_id in grouped
            if internal_id.isdigit() and int(internal_id) >= 1
        }
        highest = max(numeric.values(), default=0)
        # A chat id is small (the seller's list is in the tens of thousands).
        # A nine-digit "id" means a row was written with an order id by
        # mistake; padding to it would allocate gigabytes, so such rows keep
        # table order instead of a line number of their own.
        if highest > 2_000_000:
            self.logger.warning(
                "event=positional_export_id_too_large highest=%d", highest
            )
            numeric, highest = {}, 0
        lines: List[str] = [""] * highest

        values: Dict[str, str] = {}
        for internal_id, group in grouped.items():
            if not self._row_matches_export_filter(group[0], account, id_range):
                # Excluded by the account / id-range filter: its line was
                # already allocated blank above, so the gutter stays aligned.
                continue
            value = master_list_value(group)[0]
            # A value carrying a line break would push every later record
            # one line down and break the id/line alignment for good.
            values[internal_id] = " ".join(str(value).splitlines()).strip()

        for internal_id, number in numeric.items():
            if internal_id in values:
                lines[number - 1] = values[internal_id]

        # A non-numeric id cannot own a line number; it keeps one line each,
        # in table order, after the padded block.
        leftovers = sorted(
            (key for key in values if key not in numeric),
            key=lambda key: (0, int(key), "") if key.isdigit() else (1, 0, key),
        )
        lines.extend(values[key] for key in leftovers)
        return lines

    @staticmethod
    def _parse_id_bound(value: Any) -> Optional[int]:
        """Coerce one id-range bound to an int, or ``None`` when unset/invalid."""
        text = str(value if value is not None else "").strip()
        if not text:
            return None
        try:
            return int(text)
        except (TypeError, ValueError):
            return None

    def _row_matches_export_filter(
        self, row: Dict[str, Any], account: Any, id_range: Any,
    ) -> bool:
        """True when ``row`` passes the account and/or id-range export filter.

        Both filters are optional and combine with AND.  A row with an empty
        ``account`` (a legacy CSV written before the column existed, or a
        Notepad-format source) only passes when no account filter is set, so
        picking an account never silently exports untagged rows.  An id
        outside the range (or a non-numeric id under a range filter) fails.
        """
        wanted_account = str(account if account is not None else "").strip()
        low = high = None
        if isinstance(id_range, (list, tuple)) and len(id_range) == 2:
            low = self._parse_id_bound(id_range[0])
            high = self._parse_id_bound(id_range[1])

        if wanted_account:
            if str(row.get("account") or "").strip() != wanted_account:
                return False
        if low is not None or high is not None:
            try:
                iid = int(str(row.get("internal_id") or "").strip())
            except (TypeError, ValueError):
                return False
            if low is not None and iid < low:
                return False
            if high is not None and iid > high:
                return False
        return True

    def _filter_export_rows(
        self, rows: list, account: Any, id_range: Any,
    ) -> list:
        """Narrow export rows to one account and/or a span of internal ids.

        Used by the Excel / CSV export, which simply drops non-matching rows.
        """
        wanted_account = str(account if account is not None else "").strip()
        if not wanted_account and not (
            isinstance(id_range, (list, tuple)) and len(id_range) == 2
        ):
            return rows
        return [
            row for row in rows
            if self._row_matches_export_filter(row, account, id_range)
        ]

    def export_selected_orders(self, fmt: Any = "xlsx", rows: Any = None) -> Dict[str, Any]:
        kind = str(fmt or "xlsx").strip().lower()
        if kind not in ("xlsx", "csv", "txt", "notepad"):
            return {"ok": False, "error": "unknown export format: %s" % kind}
        payload = rows if isinstance(rows, list) else []
        clean = []
        for item in payload:
            if isinstance(item, dict):
                clean.extend(self._export_rows([item]))
        if not clean:
            return {"ok": False, "error": "no rows selected"}
        lines = None
        if kind in ("notepad", "txt"):
            lines = self._selected_notepad_lines(clean, None, None)
            written = sum(1 for line in lines if line.strip())
        else:
            written = len(clean)
        folder = self._export_dir()
        try:
            os.makedirs(folder, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            suffix = "txt" if kind in ("notepad", "txt") else kind
            path = os.path.join(folder, "selected_%s.%s" % (stamp, suffix))
            if lines is not None:
                with open(path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write("\n".join(lines) + ("\n" if lines else ""))
            elif kind == "xlsx":
                self._write_xlsx(path, clean)
            else:
                self._write_csv(path, clean)
        except Exception as exc:
            self.logger.warning("event=export_selected_failed format=%s error=%s", kind, exc)
            return {"ok": False, "error": str(exc)}
        self.logger.info(
            "event=export_selected format=%s rows=%d path=%s", kind, written, path
        )
        try:
            os.startfile(path)
        except Exception:
            pass
        return {"ok": True, "path": path, "rows": written, "format": kind}

    def export_orders_as(
        self, fmt: Any = "xlsx", selected_dates: Any = None,
        date_mode: Any = "last", account: Any = None, id_range: Any = None,
    ) -> Dict[str, Any]:
        """Export files; Notepad output is scoped to selected dates only.

        ``account`` and ``id_range`` (a ``(from_id, to_id)`` pair) narrow the
        **Excel / CSV** export to one WhatsApp account and/or a span of
        internal ids.  They deliberately do **not** touch the Notepad / TXT
        path: that export is positional and date-scoped, and a `.txt` row
        carries no account column, so filtering it here would break the
        line-aligned list the seller reads next to Notepad++'s gutter.

        Selecting :data:`ALL_DATES` in the date filter exports one positional
        Notepad list for **all** dates (line N = internal chat N, blanks kept).
        """
        kind = str(fmt or "xlsx").strip().lower()
        if kind not in ("xlsx", "csv", "txt", "notepad"):
            return {"ok": False, "error": "unknown export format: %s" % kind}

        if isinstance(selected_dates, str):
            dates = [selected_dates.strip()] if selected_dates.strip() else []
        elif isinstance(selected_dates, (list, tuple, set)):
            dates = list(dict.fromkeys(
                str(value or "").strip() for value in selected_dates
                if str(value or "").strip()
            ))
        else:
            dates = []
        # Both the "Export Notepad" and "Export TXT" buttons are the same
        # positional, date-scoped list - never a whole-table dump.
        positional = kind in ("notepad", "txt")
        if positional and not dates:
            return {"ok": False, "error": "select a date before exporting to Notepad++"}

        if positional:
            mode = "order" if str(date_mode or "last").strip().lower() == "order" else "last"
            groups = self._selected_notepad_rows(dates, mode)
            if not any(groups.values()):
                return {"ok": False, "error": "there are no orders for the selected date(s)"}
            rows = []          # the Notepad file is written per date, never wholesale
        else:
            groups = {}
            rows = self.get_orders()
            rows = self._filter_export_rows(rows, account, id_range)
            if not rows:
                return {"ok": False, "error": "there are no orders to export yet"}

        folder = self._export_dir()
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        if positional:
            results = []
            try:
                for date, date_rows in groups.items():
                    if not date_rows:
                        continue
                    if date == ALL_DATES:
                        # One positional list for the whole file, not a
                        # date-named file.  Line N still carries chat N only.
                        filename = "all-data.txt"
                    else:
                        try:
                            parsed = datetime.strptime(date, "%Y-%m-%d")
                        except ValueError:
                            try:
                                parsed = datetime.strptime(date, "%d-%m-%Y")
                            except ValueError:
                                return {"ok": False, "error": "invalid selected date: %s" % date}
                        filename = "{}-{}-{}.txt".format(
                            parsed.day, parsed.month, parsed.year
                        )
                    path = os.path.join(folder, filename)
                    # The account / id-range filter narrows which ids write a
                    # value; excluded ids keep their blank line, so the
                    # positional id/line alignment the seller reads in
                    # Notepad++ is preserved.
                    lines = self._selected_notepad_lines(date_rows, account, id_range)
                    with open(path, "w", encoding="utf-8", newline="\n") as fh:
                        fh.write("\n".join(lines) + ("\n" if lines else ""))
                    # Count the ids that actually wrote a value, not the
                    # padded line count — excluded ids leave a blank line.
                    written = sum(1 for line in lines if line.strip())
                    results.append({"path": path, "rows": written})
                    try:
                        os.startfile(path)  # type: ignore[attr-defined]
                    except Exception:
                        pass
            except Exception as exc:
                self.logger.warning("event=export_failed format=%s error=%s", kind, exc)
                return {"ok": False, "error": str(exc)}
            return {
                "ok": True, "files": results, "path": results[0]["path"],
                "rows": sum(item["rows"] for item in results), "format": kind,
            }

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(folder, "orders_%s.%s" % (stamp, kind))
        try:
            if kind == "xlsx":
                self._write_xlsx(path, rows)
            elif kind == "csv":
                self._write_csv(path, rows)
            else:
                self._write_txt(path, rows)
        except Exception as exc:
            self.logger.warning("event=export_failed format=%s error=%s", kind, exc)
            return {"ok": False, "error": str(exc)}

        self.logger.info("event=export format=%s rows=%d path=%s", kind, len(rows), path)
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception:
            pass
        return {"ok": True, "path": path, "rows": len(rows), "format": kind}

    # ------------------------------------------------------------------
    # Merge an old Notepad list with the extracted order ids
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_uploaded_notepad(text: Any) -> Tuple[Dict[str, str], List[str]]:
        """Read a seller-supplied Notepad list into ``{internal_id: value}``.

        Two layouts the app itself writes are accepted:

        * positional — line N is internal chat N and carries only the value;
        * ``id<TAB>value`` — the explicit-id (``fill``) master-list layout.

        Duplicate ids with different values are reported, never silently
        dropped.  Returns ``(values, duplicate_ids)``.
        """
        raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
        lines = raw.split("\n")
        explicit = any("\t" in line for line in lines if line.strip())
        values: Dict[str, str] = {}
        duplicates: List[str] = []
        for number, line in enumerate(lines, start=1):
            text_line = line.strip()
            if not text_line:
                continue
            if explicit:
                if "\t" not in text_line:
                    continue
                internal_id, _, value = text_line.partition("\t")
                internal_id, value = internal_id.strip(), value.strip()
            else:
                internal_id, value = str(number), text_line
            if not internal_id or not value:
                continue
            if internal_id in values and values[internal_id] != value:
                duplicates.append(internal_id)
            values[internal_id] = value
        return values, duplicates

    def _merge_app_values(
        self, dates: Any, date_mode: Any, id_range: Any = None,
    ) -> Dict[str, str]:
        """Our extracted values for the chosen scope, keyed by internal id.

        ``dates`` may be a date list, ``ALL_DATES`` (everything), or empty
        (also everything).  ``id_range`` narrows the result to a chat-id span.
        """
        if isinstance(dates, str):
            selected = [dates.strip()] if dates.strip() else []
        elif isinstance(dates, (list, tuple, set)):
            selected = [str(v or "").strip() for v in dates if str(v or "").strip()]
        else:
            selected = []
        if not selected:
            selected = [ALL_DATES]
        mode = "order" if str(date_mode or "last").strip().lower() == "order" else "last"
        groups = self._selected_notepad_rows(selected, mode)
        rows = [row for group in groups.values() for row in group]
        rows = self._filter_export_rows(rows, None, id_range)

        values: Dict[str, str] = {}
        # One value per chat: a multi-order chat must resolve through
        # ``master_list_value`` with *all* its rows, otherwise the first row's
        # raw order id would win over the customer name.
        grouped: Dict[str, list] = {}
        for row in rows:
            internal_id = str(row.get("internal_id") or "").strip()
            if internal_id:
                grouped.setdefault(internal_id, []).append(row)
        for internal_id, group in grouped.items():
            value = str(master_list_value(group)[0] or "").strip()
            if not value:
                continue
            values[internal_id] = value
        return values

    def _merged_result(
        self, uploaded_text: Any, dates: Any, date_mode: Any, id_range: Any = None,
    ) -> Dict[str, Any]:
        """Compute the merged positional list plus every warning to show."""
        old, duplicate_ids = self._parse_uploaded_notepad(uploaded_text)
        new = self._merge_app_values(dates, date_mode, id_range)

        conflicts: List[Dict[str, str]] = []
        warnings: List[str] = []
        for internal_id in duplicate_ids:
            warnings.append(
                "Duplicate raw number %s in the uploaded file — the last value won."
                % internal_id
            )
        merged = dict(old)
        for internal_id, value in new.items():
            if internal_id in old and old[internal_id] != value:
                conflicts.append({
                    "internal_id": internal_id,
                    "old": old[internal_id],
                    "new": value,
                })
            merged[internal_id] = value  # freshly extracted data wins

        numeric = {
            int(internal_id): value
            for internal_id, value in merged.items()
            if internal_id.isdigit() and int(internal_id) >= 1
        }
        highest = max(numeric, default=0)
        if highest > 2_000_000:
            # A bogus 15-digit "chat id" would allocate gigabytes of blanks.
            warnings.append(
                "An internal id is implausibly large (%d) - wrote rows "
                "in id order instead of positional lines." % highest
            )
            lines = ["%s\t%s" % (key, merged[key]) for key in sorted(merged)]
            highest = len(lines)
        else:
            lines = [numeric.get(number, "") for number in range(1, highest + 1)]

        preview = []
        for number, value in enumerate(lines, start=1):
            if value:
                preview.append({"line": number, "value": value})
            if len(preview) >= 80:
                break

        # A short breakdown for the UI so "22 old + 382 ours = 382" is not a
        # mystery: the merge is keyed by chat id, so overlapping chats are
        # counted once and only *different* values become conflicts.
        old_ids, new_ids = set(old), set(new)
        conflict_ids = {item["internal_id"] for item in conflicts}
        overlap = old_ids & new_ids
        return {
            "ok": True,
            "lines": lines,
            "preview": preview,
            "uploaded_count": len(old),
            "our_count": len(new),
            "merged_count": sum(1 for value in lines if value),
            "highest_id": highest,
            "total_lines": len(lines),
            "breakdown": {
                "old_only": len(old_ids - new_ids),
                "app_only": len(new_ids - old_ids),
                "same_value": len(overlap - conflict_ids),
                "conflicts": len(conflict_ids),
            },
            "conflicts": conflicts,
            "warnings": warnings,
        }

    def preview_merge(
        self, uploaded_text: Any = "", dates: Any = None,
        date_mode: Any = "last", id_range: Any = None,
    ) -> Dict[str, Any]:
        """Check an uploaded old list against our data without writing a file."""
        try:
            result = self._merged_result(uploaded_text, dates, date_mode, id_range)
        except Exception as exc:
            self.logger.warning("event=merge_preview_failed error=%s", exc)
            return {"ok": False, "error": str(exc)}
        result.pop("lines", None)
        return result

    def export_merge(
        self, uploaded_text: Any = "", dates: Any = None,
        date_mode: Any = "last", id_range: Any = None,
        allow_conflicts: bool = False,
    ) -> Dict[str, Any]:
        """Write the merged positional list to ``exports/`` and open it.

        Refuses (with ``needs_confirmation``) while a duplicate / conflicting
        raw number exists and ``allow_conflicts`` is not set, so the UI can
        warn the seller before anything is written.
        """
        try:
            result = self._merged_result(uploaded_text, dates, date_mode, id_range)
        except Exception as exc:
            self.logger.warning("event=merge_export_failed error=%s", exc)
            return {"ok": False, "error": str(exc)}
        problems = result["conflicts"] + [
            {"internal_id": w, "old": "", "new": ""} for w in result["warnings"]
        ]
        if problems and not allow_conflicts:
            return {
                "ok": False, "needs_confirmation": True,
                "conflicts": result["conflicts"], "warnings": result["warnings"],
                "error": "duplicate numbers found - confirm before export",
            }
        folder = self._export_dir()
        try:
            os.makedirs(folder, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = os.path.join(folder, "merged_%s.txt" % stamp)
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(result["lines"]) + ("\n" if result["lines"] else ""))
        except Exception as exc:
            self.logger.warning("event=merge_export_failed error=%s", exc)
            return {"ok": False, "error": str(exc)}
        self.logger.info(
            "event=merge_export rows=%d conflicts=%d path=%s",
            result["merged_count"], len(result["conflicts"]), path,
        )
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception:
            pass
        return {
            "ok": True, "path": path, "rows": result["merged_count"],
            "conflicts": result["conflicts"], "warnings": result["warnings"],
        }

    def _export_rows(self, rows: list) -> List[Dict[str, str]]:
        """The export rows, every column present (empty string when absent)."""
        out: List[Dict[str, str]] = []
        for row in rows or []:
            item = {key: str(row.get(key) or "").strip() for key in self._EXPORT_COLUMNS}
            item["internal_id"] = str(row.get("internal_id") or "").strip()
            item["order_id"] = str(row.get("order_id") or "").strip()
            out.append(item)
        return out

    def _write_xlsx(self, path: str, rows: list) -> None:
        """Write a real Excel workbook with the standard library only.

        A ``.xlsx`` is just a zip of XML parts, so there is no wheel to import:
        the client runs under whatever Python the machine provides (3.10, 3.12
        or the frozen bundle) and a missing openpyxl turned every Excel export
        into ``No module named 'openpyxl'``.  The layout is unchanged: sheet
        ``Orders``, the same header row, the same column widths, and every
        value written as **text** (an 18-digit order id keeps its digits
        instead of becoming 3.53857E+17).
        """
        import zipfile

        columns = list(self._EXPORT_COLUMNS)
        letters = "ABCDEFGHIJ"
        items = self._export_rows(rows)
        esc = self._xlsx_escape

        def cell(ref: str, text: Any, style: int = 0) -> str:
            mark = ' s="%d"' % style if style else ""
            return (
                '<c r="%s" t="inlineStr"%s><is><t xml:space="preserve">%s'
                "</t></is></c>" % (ref, mark, esc(text))
            )

        body = ['<row r="1">%s</row>' % "".join(
            cell("%s1" % letters[index], title, 1)
            for index, title in enumerate(columns)
        )]
        for number, item in enumerate(items, start=2):
            body.append('<row r="%d">%s</row>' % (number, "".join(
                cell("%s%d" % (letters[index], number), item.get(key, ""))
                for index, key in enumerate(columns)
            )))

        widths = "".join(
            '<col min="%d" max="%d" width="%d" customWidth="1"/>'
            % (index + 1, index + 1, width)
            for index, width in enumerate(self._XLSX_WIDTHS[:len(columns)])
        )
        sheet = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main">'
            '<dimension ref="A1:%s%d"/>'
            '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
            '<sheetFormatPr defaultRowHeight="15"/>'
            "<cols>%s</cols><sheetData>%s</sheetData></worksheet>"
        ) % (letters[len(columns) - 1], len(items) + 1, widths, "".join(body))

        styles = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main">'
            '<fonts count="2">'
            '<font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
            "</fonts>"
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/>'
            "<diagonal/></border></borders>"
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" '
            'borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" '
            'borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" '
            'borderId="0" xfId="0" applyFont="1"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" '
            'builtinId="0"/></cellStyles>'
            "</styleSheet>"
        )
        parts = {
            "[Content_Types].xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
                'content-types">'
                '<Default Extension="rels" ContentType="application/'
                'vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/xl/workbook.xml" ContentType="application/'
                'vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                '<Override PartName="/xl/worksheets/sheet1.xml" ContentType='
                '"application/vnd.openxmlformats-officedocument.spreadsheetml'
                '.worksheet+xml"/>'
                '<Override PartName="/xl/styles.xml" ContentType="application/'
                'vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                "</Types>"
            ),
            "_rels/.rels": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/'
                'package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships/officeDocument" '
                'Target="xl/workbook.xml"/>'
                "</Relationships>"
            ),
            "xl/workbook.xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/'
                'spreadsheetml/2006/main" xmlns:r="http://schemas.'
                'openxmlformats.org/officeDocument/2006/relationships">'
                "<bookViews><workbookView/></bookViews>"
                '<sheets><sheet name="Orders" sheetId="1" r:id="rId1"/></sheets>'
                "</workbook>"
            ),
            "xl/_rels/workbook.xml.rels": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/'
                'package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships/worksheet" '
                'Target="worksheets/sheet1.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                "</Relationships>"
            ),
            "xl/styles.xml": styles,
            "xl/worksheets/sheet1.xml": sheet,
        }
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as book:
            for name, text in parts.items():
                book.writestr(name, text)

    def _write_csv(self, path: str, rows: list) -> None:
        """Write the rows as comma-separated values."""
        with open(path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(
                fh, fieldnames=[str(key) for key in self._EXPORT_COLUMNS]
            )
            writer.writeheader()
            for item in self._export_rows(rows):
                writer.writerow(item)

    def _write_txt(self, path: str, rows: list) -> None:
        """Write a tab-separated plain-text list."""
        headers = [self._EXPORT_HEADERS[key] for key in self._EXPORT_COLUMNS]
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\t".join(headers) + "\n")
            for item in self._export_rows(rows):
                fh.write("\t".join(item.get(key, "") for key in self._EXPORT_COLUMNS) + "\n")

    def _master_list_ids(self) -> List[str]:
        """The internal ids in the seller's own Notepad++ list, in file order.

        The "Export Notepad" button is meant to hand the seller *their* list
        back, filled in — so the ids come from ``output.notepad_file`` and not
        from whatever happens to sit in the Orders table.  That keeps a chat
        that yielded nothing on a blank line, and keeps an old id from another
        day out of the file.  Returns ``[]`` when no list is configured or it
        cannot be read (the export then falls back to the ids in the table).
        """
        path = self._notepad_output_file()
        if not path or not os.path.isfile(path):
            return []
        ids: List[str] = []
        seen: set = set()
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    match = re.match(r"^\s*(\d+)", line)
                    if not match:
                        continue
                    internal_id = match.group(1)
                    if internal_id in seen:
                        continue
                    seen.add(internal_id)
                    ids.append(internal_id)
        except OSError as exc:
            self.logger.warning(
                "event=master_list_unreadable path=%s error=%s", path, exc
            )
            return []
        return ids

    def _notepad_lines(self, rows: list) -> List[str]:
        """One master-list line per internal id.

        Two layouts, matching ``output.notepad_mode``:

        * ``index`` / ``positional`` — the **line number is the internal chat
          id**, so line 16766 holds chat 16766's value and the file is
          blank-padded up to it.  The line carries the value only.
        * ``fill`` (and anything else) — ``<id><TAB><value>``.

        The ids come from the seller's own list (``output.notepad_file``) when
        one is configured, so the export is a filled-in copy of *their* file:
        gaps stay blank and ids from another day do not sneak in.
        """
        notepad_mode = str(
            (self.config.get("output", {}) or {}).get("notepad_mode") or ""
        ).strip().lower()
        if notepad_mode in ("index", "positional", "padded"):
            return self._index_notepad_lines(rows)

        grouped: Dict[str, list] = {}
        for row in rows or []:
            internal_id = str(row.get("internal_id") or "").strip()
            if not internal_id:
                continue
            grouped.setdefault(internal_id, []).append(row)

        def _sort_key(internal_id: str):
            """Ascending ids, like the seller's own list (numbers first)."""
            return (0, int(internal_id), "") if internal_id.isdigit() else (
                1, 0, internal_id
            )

        roster = self._master_list_ids()
        if not roster:
            # The Orders table is sorted newest-first; a master list is read in
            # id order, so the export writes 1265, 1266, 1267 ...
            roster = sorted(grouped, key=_sort_key)

        lines: List[str] = []
        for internal_id in roster:
            value, _notice, _kind = master_list_value(grouped.get(internal_id) or [])
            lines.append(f"{internal_id}\t{value}" if value else internal_id)
        return lines

    def _index_notepad_lines(self, rows: list) -> List[str]:
        """The positional master list: line N holds chat N's value, nothing else.

        Line 1 is chat 1, line 16766 is chat 16766, so the file is padded with
        blank lines above the first id.  The length is the longer of the
        seller's current list and the highest id in the table, and an id whose
        chat yielded nothing keeps its (empty) line.
        """
        grouped: Dict[str, list] = {}
        for row in rows or []:
            internal_id = str(row.get("internal_id") or "").strip()
            if not internal_id:
                continue
            grouped.setdefault(internal_id, []).append(row)

        # Values already on disk stand in for an id the table no longer has.
        existing: Dict[str, str] = {}
        length = 0
        path = self._notepad_output_file()
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    for number, line in enumerate(fh, start=1):
                        length = number
                        text = line.strip()
                        if text:
                            existing[str(number)] = text
            except OSError as exc:
                self.logger.warning(
                    "event=master_list_unreadable path=%s error=%s", path, exc
                )

        highest = max(
            [int(key) for key in grouped if key.isdigit()] or [0]
        )
        count = max(length, highest)

        lines: List[str] = []
        for number in range(1, count + 1):
            key = str(number)
            if grouped.get(key):
                value, _notice, _kind = master_list_value(grouped[key])
            else:
                value = existing.get(key, "")
            lines.append(value)
        return lines

    def _write_notepad(self, path: str, rows: list) -> None:
        """Write the master list exactly as the app fills it (id + TAB + value)."""
        lines = self._notepad_lines(rows)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + ("\n" if lines else ""))

    def copy_to_clipboard(self, text: Any) -> Dict[str, Any]:
        """Put ``text`` on the Windows clipboard.

        The browser's clipboard API is the primary route; this is the
        guaranteed fallback for hosts where it is blocked.  It uses the
        standard library only (a hidden ``tkinter`` root owns the clipboard).
        """
        payload = str(text or "")
        if not payload:
            return {"ok": False, "error": "nothing to copy"}
        try:
            import tkinter

            root = tkinter.Tk()
            root.withdraw()
            try:
                root.clipboard_clear()
                root.clipboard_append(payload)
                root.update()
            finally:
                root.destroy()
            return {"ok": True, "length": len(payload)}
        except Exception as exc:
            self.logger.warning("event=clipboard_failed error=%s", exc)
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Shipping labels (the dedicated Labels view)
    # ------------------------------------------------------------------
    #: Mirrors ``frameflow_config.DEFAULTS["labels"]`` so an older config.yaml
    #: without the section still gets a usable label template.
    _LABEL_DEFAULTS: Dict[str, Any] = {
        "brand": "MEESHO",
        "seller_name": "VEER HANUMAN CRAFTS",
        "seller_address": "",
        "seller_phone": "",
        "seller_gstin": "",
        "footer": "Thank you for shopping with us!",
        "show_barcode": True,
        "copies": 1,
        "width_in": 4,
        "height_in": 6,
    }

    @staticmethod
    def _label_text(value: Any, limit: int) -> str:
        return str(value or "").strip()[:limit]

    @staticmethod
    def _label_int(value: Any, default: int, low: int, high: int) -> int:
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            number = default
        return max(low, min(high, number))

    @staticmethod
    def _label_float(value: Any, default: float, low: float, high: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = default
        return max(low, min(high, number))

    @staticmethod
    def _label_bool(value: Any, default: bool = True) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        return str(value).strip().lower() not in ("0", "false", "no", "off", "")

    def _label_settings(self, values: Any = None) -> Dict[str, Any]:
        """Validated label settings, merged over ``config.yaml``."""
        data: Dict[str, Any] = dict(self._LABEL_DEFAULTS)
        configured = self.config.get("labels")
        if isinstance(configured, dict):
            data.update(configured)
        if isinstance(values, dict):
            data.update(values)
        return {
            "brand": self._label_text(data.get("brand"), 24) or "MEESHO",
            "seller_name": self._label_text(data.get("seller_name"), 80),
            "seller_address": self._label_text(data.get("seller_address"), 300),
            "seller_phone": self._label_text(data.get("seller_phone"), 24),
            "seller_gstin": self._label_text(data.get("seller_gstin"), 24),
            "footer": self._label_text(data.get("footer"), 100),
            "show_barcode": self._label_bool(data.get("show_barcode"), True),
            "copies": self._label_int(data.get("copies"), 1, 1, 50),
            "width_in": self._label_float(data.get("width_in"), 4.0, 2.0, 10.0),
            "height_in": self._label_float(data.get("height_in"), 6.0, 2.0, 10.0),
        }

    def get_label_settings(self) -> Dict[str, Any]:
        """The seller details / layout used by the Labels view."""
        return self._label_settings()

    def set_collect_mode(self, mode: Any) -> Dict[str, Any]:
        """Persist ``extraction.collect`` (``"single"`` / ``"all"``).

        Shipping labels need the customer name + address in the row, which is
        what the ``"all"`` mode writes.  The Labels view offers this as an
        explicit one-click fix instead of silently changing extraction.
        """
        value = str(mode or "").strip().lower()
        if value not in ("single", "all"):
            return {"ok": False, "error": "collect must be 'single' or 'all'"}
        previous_config = copy.deepcopy(self.config)
        self.config.setdefault("extraction", {})["collect"] = value
        if not self._persist_config(collect=value):
            self.config = previous_config
            return {
                "ok": False,
                "error": "could not save config.yaml; the collect mode was not changed.",
            }
        self.logger.info("event=collect_mode mode=%s source=labels", value)
        return {"ok": True, "collect": value}

    def save_label_settings(self, settings: Any = None) -> Dict[str, Any]:
        """Persist the Labels view fields to ``config.yaml``."""
        values = self._label_settings(settings)
        previous_config = copy.deepcopy(self.config)
        self.config["labels"] = values
        if not self._persist_config(labels=values):
            self.config = previous_config
            return {
                "ok": False,
                "error": "could not save config.yaml; the label settings were not changed.",
            }
        self.logger.info("event=label_settings saved")
        return {"ok": True, "labels": values}

    def generate_labels(self, rows: Any = None, options: Any = None) -> Dict[str, Any]:
        """Render a 4x6 PDF of shipping labels and open it.

        ``rows`` is the list of order dicts ticked in the Labels view.  When it
        is omitted the whole order list is used.  ``options`` carries the
        view's seller fields; they are saved so the next batch starts with the
        same values.
        """
        if rows is None:
            rows = self.get_orders()
        if not isinstance(rows, list) or not rows:
            return {"ok": False, "error": "there are no visible orders to label"}

        clean: List[Dict[str, str]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            clean.append({
                "internal_id": str(item.get("internal_id") or ""),
                "order_id": str(item.get("order_id") or ""),
                "name": str(item.get("name") or ""),
                "address": str(item.get("raw_address") or item.get("address") or ""),
                "timestamp": str(item.get("timestamp") or ""),
            })
        if not clean:
            return {"ok": False, "error": "there are no visible orders to label"}

        values = self._label_settings(options)
        self.config["labels"] = values
        self._persist_config(labels=values)

        folder = self._export_dir()
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(folder, "labels_%s.pdf" % stamp)
        suffix = 2
        while os.path.exists(path):
            path = os.path.join(folder, "labels_%s_%d.pdf" % (stamp, suffix))
            suffix += 1

        try:
            from labels.generator import generate_labels_pdf

            summary = generate_labels_pdf(clean, path, values)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.warning("event=labels_failed error=%s", exc)
            return {"ok": False, "error": str(exc)}

        self.logger.info(
            "event=labels rows=%d labels=%d pages=%d skipped=%d path=%s",
            len(clean), summary["labels"], summary["pages"],
            summary["skipped"], path,
        )
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception:
            pass          # opening the PDF is a convenience, not a requirement
        return {
            "ok": True,
            "path": path,
            "rows": len(clean),
            "labels": summary["labels"],
            "pages": summary["pages"],
            "skipped": summary["skipped"],
            "incomplete": summary["incomplete"],
        }

    def open_exports_folder(self) -> Dict[str, Any]:
        """Open the folder where every export lands (Excel, Notepad, PDFs)."""
        folder = self._export_dir()
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)  # type: ignore[attr-defined]
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "folder": folder}

    def open_labels_folder(self) -> Dict[str, Any]:
        """Open the exports folder (where the label PDFs land)."""
        return self.open_exports_folder()

    # ------------------------------------------------------------------
    # Public API (called from JavaScript)
    # ------------------------------------------------------------------
    def get_settings(self) -> Dict[str, Any]:
        """Current WhatsApp API settings (for the Settings view).

        The **plaintext** ``api_key`` never crosses the bridge: the payload
        carries a masked hint instead (:func:`_mask_api_key`), which the
        Settings field shows so the seller can recognise the key.  Saving it
        back unchanged is understood by :meth:`save_settings`.
        """
        api_cfg = (self.config.get("whatsapp_api", {}) or {})
        out_cfg = (self.config.get("output", {}) or {})
        processing_cfg = (self.config.get("processing", {}) or {})
        ocr_cfg = self.config.get("ocr") or {}
        if not isinstance(ocr_cfg, dict):
            ocr_cfg = {}
        return {
            "provider": api_cfg.get("provider", "neonize"),
            "base_url": api_cfg.get("base_url", ""),
            "api_key": _mask_api_key(api_cfg.get("api_key", "")),
            "session_name": api_cfg.get("session_name", "default"),
            "collect": (self.config.get("extraction", {}) or {}).get("collect", "single"),
            # Non-fatal problems found in config.yaml (shown by the UI).
            "config_problems": list(self._config_problems),
            # Installed version + the GitHub update preferences.
            "version": APP_VERSION,
            "update": self._update_config(),
            "output_file": os.path.basename(self._output_file()),
            "notepad_file": os.path.basename(self._notepad_output_file()) if self._notepad_output_file() else "",
            "notepad_mode": out_cfg.get("notepad_mode", "index"),
            # Parallelism: how many chats at once, and the shared Lens budget.
            "chat_workers": _worker_count(processing_cfg.get("chat_workers"), 4),
            "ocr_workers": _worker_count(processing_cfg.get("ocr_workers"), 4),
            # A clean empty Windows OCR read skips Lens (ocr.skip_lens_on_empty_local).
            "skip_lens_on_empty_local": _bool_setting(
                ocr_cfg.get("skip_lens_on_empty_local"), True
            ),
        }

    # ------------------------------------------------------------------
    # Licence activation (one time per PC)
    # ------------------------------------------------------------------
    def _licence_config(self) -> Dict[str, Any]:
        """The ``licence:`` block with the built-in defaults filled in."""
        block = self.config.get("licence") or {}
        if not isinstance(block, dict):
            block = {}
        return {
            "public_key": str(block.get("public_key") or LICENCE_PUBLIC_KEY or ""),
            "ledger_url": str(block.get("ledger_url") or LICENCE_LEDGER_URL or ""),
            "require_online": bool(block.get("require_online", False)),
            "offline_grace_days": int(block.get("offline_grace_days", 7) or 0),
        }

    def _build_licence_checker(self) -> LicenceVerifier:
        """Paint the verifier once; it reads state/licence.json on demand."""
        cfg = self._licence_config()
        return LicenceVerifier(
            os.path.join(self.folders["state"]),
            public_key=cfg["public_key"],
            ledger_url=cfg["ledger_url"],
            require_online=cfg["require_online"],
            offline_grace_days=cfg["offline_grace_days"],
        )

    def get_licence_state(self, check_online: Any = True) -> Dict[str, Any]:
        """What the activation screen / Settings card should show.

        This is the *gate*: the UI only reveals the app when ``trusted`` is
        true.  It never raises — a licence problem is a normal result.

        A build that carries the msguard key answers through the **strict**
        verifier: two licence vocabularies would let the card say "valid" while
        the run gate refused (or the other way round), and the strict one is
        the only one the seller can revoke.
        """
        if self._guard_configured():
            return self.get_guard_state(check_online)
        try:
            status = self._licence.status(check_online=bool(check_online))
        except Exception as exc:  # never break the window over a licence read
            self.logger.error("licence: status failed: %s", exc)
            return {
                "activated": False,
                "trusted": False,
                "code": "error",
                "reason": f"the licence file could not be read ({exc.__class__.__name__})",
                "configured": False,
            }
        status["summary"] = licence_summary(status)
        return status

    def activate_licence(self, key: Any = "", record: Any = None) -> Dict[str, Any]:
        """Activate this PC with a licence key, or with a pasted licence file."""
        try:
            result = self._licence.activate(str(key or ""), record)
        except Exception as exc:
            self.logger.error("licence: activation failed: %s", exc)
            return {"ok": False, "code": "error",
                    "reason": f"activation failed ({exc.__class__.__name__})"}
        if result.get("ok"):
            self.logger.info(
                "licence: activated key=%s device=%s",
                result.get("key_hint") or "-",
                result.get("device_id") or "-",
            )
        else:
            self.logger.warning(
                "licence: activation refused code=%s reason=%s",
                result.get("code"),
                result.get("reason"),
            )
        return result

    def check_licence(self) -> Dict[str, Any]:
        """Re-check the published ledger now (the *Check again* button)."""
        if self._guard_configured():
            # *Check again* must ask the same source the run gate trusts, or a
            # revoked key would look active until the next restart.
            return self.check_guard()
        try:
            self._licence.refresh_online()
        except Exception as exc:
            self.logger.warning("licence: online check failed: %s", exc)
        return self.get_licence_state()

    def deactivate_licence(self) -> Dict[str, Any]:
        """Forget this PC's licence so the seller can bind it elsewhere."""
        if self._guard_configured():
            return self.deactivate_guard()
        try:
            self._licence.deactivate()
        except Exception as exc:
            self.logger.error("licence: deactivation failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        self.logger.info("licence: deactivated on this PC")
        return {"ok": True}

    def get_licence_key_hint(self) -> Dict[str, Any]:
        """The masked key + device id, for the Settings card and support."""
        status = self.get_licence_state(check_online=False)
        return {
            "key_hint": status.get("key_hint") or "",
            "device_id": status.get("device_id") or "",
            "name": status.get("name") or "",
            "plan": status.get("plan") or "",
            "expires_at": status.get("expires_at") or "",
            "lifetime": bool(status.get("lifetime")),
            "days_left": status.get("days_left"),
        }

    def _licence_gate(self) -> str:
        """The reason a run may not start (``""`` = go ahead).

        The activation overlay hides the dashboard, but the bridge is the real
        border between the page and the worker: a stale page, a devtools call
        or a window restored after the licence was revoked would otherwise
        collect orders on a PC whose licence is missing, expired, revoked or
        bound to another machine.  The check itself is **local** - no network -
        so pressing RUN never waits on GitHub; the online verdict is already
        cached in ``state/licence.json`` by the start-up check, and a cached
        *revoked* refuses here even when the ledger cannot be reached.
        """
        if self._guard_configured():
            # The strict one-key-one-PC system supersedes the legacy one as soon
            # as this build carries a signing key - never two gates at once.
            return self.guard_gate()
        try:
            status = self._licence.status(check_online=False)
            revoked = bool(self._licence.store.is_revoked_locally())
        except Exception as exc:
            self.logger.warning("licence: gate check failed: %s", exc)
            if _is_development_build():
                # A developer workspace must not be bricked by a broken state
                # folder; a shipped build must never fail open.
                return ""
            return (
                "licence problem - the licence check could not run "
                "(configuration_corrupted)"
            )
        if revoked:
            return (
                "this licence was revoked by the seller - ask them to restore "
                "it before collecting orders"
            )
        if status.get("trusted"):
            return ""
        reason = str(status.get("reason") or "the licence is not valid").strip()
        return f"licence problem - {reason}"

    # ------------------------------------------------------------------
    # Licence (msguard) - one key, one PC, checked every 30 minutes
    # ------------------------------------------------------------------
    @staticmethod
    def _integrity_verdict() -> Dict[str, Any]:
        """The anti-tamper verdict the licence gate consumes (Layer 4).

        A shipped build whose manifest is missing, unsigned, or whose critical
        files changed answers ``ok: False`` and the licence check refuses.
        A source run answers ``skipped`` which never fails.  Never raises.
        """
        try:
            return integrity.preflight(ROOT)
        except Exception:  # noqa: BLE001 - a crash is not tampering
            return {"ok": True, "skipped": "integrity check unavailable"}

    @staticmethod
    def _integrity_spot_check() -> bool:
        """One random pinned-file re-verification for the 30-min monitor.

        Returns ``True`` when the install looks tampered (missing manifest or
        a changed file).  Cheap: one file hash per tick.
        """
        try:
            ok, present = integrity.spot_check(ROOT)
            return bool(present and not ok)
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _guard_configured() -> bool:
        """True when the strict licence core must gate this build.

        A plain ``except: return False`` would *fail open*: a tampered build
        could break ``client_guard.pubkey`` and run unlocked.  In a shipped
        (frozen) build an unreadable **or missing** key module therefore
        answers ``True`` so the gates below refuse instead of falling through
        to the legacy verifier (which treats an empty public key as trusted).
        Only an explicit development workspace is allowed to run without a
        licence core.
        """
        try:
            configured = bool(guard_pubkey.is_configured())
        except Exception as exc:
            log = logging.getLogger("ordercart")
            if _is_development_build():
                log.warning(
                    "licence: public key module unavailable in a dev workspace: %s",
                    exc,
                )
                return False
            log.error(
                "SECURITY: licence configuration corrupted - the public key "
                "module failed (%s); refusing to run unlocked",
                exc,
            )
            return True
        if configured:
            return True
        if not _is_development_build():
            # A shipped build always carries the licence core.  A missing key
            # is corruption, not a developer workspace: keep the strict gate
            # in charge so get_guard_state() / guard_gate() fail closed.
            return True
        return False

    @staticmethod
    def _guard_configuration_problem() -> str:
        """A fatal description of a broken licence core, or ``""`` when sane.

        This is the difference between "the seller never generated a key yet"
        (a legitimate developer build: ``""``, runs unlocked) and "this build
        was tampered with / corrupted" (an active build: a message, fail
        closed with the ``configuration_corrupted`` code).
        """
        try:
            configured = bool(guard_pubkey.is_configured())
        except Exception as exc:
            return f"the licence public key module failed ({exc.__class__.__name__})"
        if configured:
            try:
                if guard_pubkey.public_key() is None:
                    return "the embedded licence public key is unreadable"
            except Exception as exc:
                return (
                    "the embedded licence public key could not be parsed "
                    f"({exc.__class__.__name__})"
                )
            return ""
        if _is_development_build():
            return ""
        return "this build ships no licence public key"

    def _guard_config(self) -> Dict[str, Any]:
        """The ``licence:`` block's msguard knobs (all optional).

        In a **shipped** build the licence endpoint is part of the product, not
        a preference: ``data/config.yaml`` is customer-writable, so a forged
        ``msguard_gist`` / ``msguard_gist_file`` / ``offline_grace_days`` would
        otherwise let a customer point the verifier at a ledger they control or
        stretch the offline window past a revocation.  A frozen (or
        ``ORDERCART_RELEASE=1``) build therefore pins the embedded Gist id, its
        file and the ledger fallback, and clamps the grace period to the
        shipped default.  The public key is never read from config at all
        (``Guard`` uses :mod:`client_guard.pubkey`).
        """
        block = self.config.get("licence") or {}
        if not isinstance(block, dict):
            block = {}
        try:
            grace = int(block.get("offline_grace_days", OFFLINE_GRACE_DAYS))
        except (TypeError, ValueError):
            grace = OFFLINE_GRACE_DAYS
        grace = max(0, grace)
        shipped = not _is_development_build()
        if shipped:
            if str(block.get("msguard_gist", guard_pubkey.GIST_ID) or "") not in {
                "", guard_pubkey.GIST_ID
            }:
                self.logger.warning(
                    "licence: ignoring config.yaml msguard_gist override in a "
                    "shipped build"
                )
            if grace != OFFLINE_GRACE_DAYS:
                self.logger.warning(
                    "licence: clamping offline_grace_days %s -> %s in a shipped build",
                    grace, OFFLINE_GRACE_DAYS,
                )
            grace = OFFLINE_GRACE_DAYS
            return {
                "repo": guard_pubkey.LEDGER_REPO,
                "path": guard_pubkey.LEDGER_PATH,
                "branch": guard_pubkey.LEDGER_BRANCH,
                "gist_id": guard_pubkey.GIST_ID,
                "gist_file": guard_pubkey.GIST_FILE,
                "offline_grace_days": grace,
                "require_online": bool(block.get("require_online", False)),
            }
        return {
            "repo": str(block.get("msguard_repo") or guard_pubkey.LEDGER_REPO),
            "path": str(block.get("msguard_path") or guard_pubkey.LEDGER_PATH),
            "branch": str(block.get("msguard_branch") or guard_pubkey.LEDGER_BRANCH),
            "gist_id": str(block.get("msguard_gist", guard_pubkey.GIST_ID) or ""),
            "gist_file": str(
                block.get("msguard_gist_file") or guard_pubkey.GIST_FILE
            ),
            "offline_grace_days": grace,
            "require_online": bool(block.get("require_online", False)),
        }

    def _require_online(self) -> bool:
        block = self.config.get("licence") or {}
        if not isinstance(block, dict):
            return False
        return bool(block.get("require_online", False))

    def _build_guard(self) -> Guard:
        """The strict verifier; it reads (and seals) ``state/guard.bin``."""
        cfg = self._guard_config()
        return Guard(
            self.folders["state"],
            repo=cfg["repo"],
            path=cfg["path"],
            branch=cfg["branch"],
            # The online licence database is the seller's secret Gist; a build
            # that must read a repository file instead sets
            # ``licence.msguard_gist: ""`` in config.yaml.  A shipped build
            # ignores that override (see ``_guard_config``).
            gist_id=cfg["gist_id"],
            gist_file=cfg["gist_file"],
            offline_grace_days=cfg["offline_grace_days"],
            logger=self.logger,
            # The shipped app is strict: the moment the seller's **verified**
            # list refuses this PC (revoked / deleted / expired / bound to
            # another machine) the sealed record is deleted from disk, so a
            # restart - or a later offline start - cannot fall back to the
            # cached row and quietly keep running a dead key.
            purge_on_refusal=True,
            # Layer 4: the anti-tamper verdict is part of the licence verdict
            # in a shipped build.  ``integrity.preflight`` is cheap (a manifest
            # read + one SHA-256 per pinned file); a source run has no
            # protected build and answers skipped, which never fails.
            integrity_fn=Api._integrity_verdict,
        )

    def _guard_state(self, status: Dict[str, Any]) -> Dict[str, Any]:
        """Decorate one msguard verdict for the page (the one place that does).

        Adds the summary line, the aliases the older activation overlay speaks
        (``trusted`` / ``activated`` / ``device_id``), the licence-card fields
        (``name`` / ``plan`` / ``expires_at``) and - on a final refusal - the
        ``lock_reason`` the lock screen prints.
        """
        out = dict(status)
        # A missing / unreadable public key makes Guard.status() answer
        # ``unlocked: True`` ("this build carries no licence public key"), which
        # is right for a developer build but must never unlock a shipped one.
        # Fail closed here so the Licence card, *Check again* and the RUN gate
        # all read the same refusal.
        problem = self._guard_configuration_problem()
        if problem:
            self.logger.error(
                "SECURITY: licence configuration corrupted - %s "
                "(code=configuration_corrupted); failing closed",
                problem,
            )
            out.update({
                "licensed": False,
                "unlocked": False,
                "trusted": False,
                "activated": False,
                "code": "configuration_corrupted",
                "reason": f"the licence configuration is corrupted - {problem}",
            })
        if (
            out.get("licensed")
            and self._require_online()
            and str(out.get("online") or "") == "offline"
        ):
            out["licensed"] = False
            out["trusted"] = False
            out["activated"] = False
            out["code"] = "offline"
            out["reason"] = (
                "the licence could not be verified online - connect to the "
                "internet and start the app again"
            )
            self.logger.warning("licence: require_online refused an offline verdict")
        try:
            out["summary"] = self._guard.summary(out)
        except Exception:  # a summary is decoration, never a gate
            out.setdefault("summary", "")
        out["configured"] = bool(self._guard_configured() and not problem)
        out["pc_id_display"] = self._guard.pc_id_display
        out["ledger"] = guard_pubkey.ledger_location()
        # "trusted" here means "this PC may use the app right now" - exactly
        # ``licensed`` - so the activation overlay keeps working.
        out.setdefault("trusted", bool(out.get("licensed")))
        out.setdefault("activated", bool(out.get("licensed")))
        if not out.get("device_id"):
            out["device_id"] = out["pc_id_display"]
        # The licence card ("Licensed to / Plan / Expires") reads these names.
        out["name"] = str(out.get("customer") or out.get("name") or "")
        out["plan"] = str(out.get("plan") or "")
        out["expires_at"] = str(out.get("expires_at") or out.get("expiry") or "")
        if not out.get("licensed") and not out.get("unlocked"):
            if str(out.get("code") or "") in _LOCK_CODES:
                out["lock_reason"] = _LOCK_REASON
        return out

    def get_guard_state(self, check_online: Any = True) -> Dict[str, Any]:
        """The strict verdict for the UI / support (never raises).

        ``check_online`` defaults to ``True``: opening the licence card asks
        the seller's list, so a key revoked in the last five minutes is
        reported before the seller's customer can collect anything.
        """
        try:
            status = self._guard.status(check_online=bool(check_online))
        except Exception as exc:  # a licence read must never break the window
            self.logger.error("licence: msguard status failed: %s", exc)
            return {
                "licensed": False,
                "unlocked": False,
                "code": "error",
                "reason": f"the activation record could not be checked ({exc.__class__.__name__})",
                "configured": self._guard_configured(),
            }
        return self._guard_state(status)

    def activate_guard(self, key: Any = "") -> Dict[str, Any]:
        """Activate this PC with an ``MSH-…`` key (the activation screen)."""
        problem = self._guard_configuration_problem()
        if problem:
            self.logger.error(
                "SECURITY: licence activation refused - %s "
                "(code=configuration_corrupted)",
                problem,
            )
            return {
                "ok": False,
                "licensed": False,
                "unlocked": False,
                "trusted": False,
                "code": "configuration_corrupted",
                "reason": f"the licence configuration is corrupted - {problem}",
            }
        try:
            result = self._guard.activate(str(key or ""))
        except Exception as exc:
            self.logger.error("licence: msguard activation failed: %s", exc)
            return {"ok": False, "licensed": False, "code": "error", "reason": str(exc)}
        if result.get("licensed"):
            self.logger.info(
                "licence: activated key=%s pc=%s expires=%s",
                result.get("key_hint") or "-",
                result.get("pc_short") or "-",
                result.get("expiry") or "lifetime",
            )
        else:
            self.logger.warning(
                "licence: activation refused code=%s reason=%s",
                result.get("code"),
                result.get("reason"),
            )
        result["summary"] = self._guard.summary(result)
        return result

    def restore_guard(self) -> Dict[str, Any]:
        """*Restore my licence* on the activation screen (no key typed).

        Clears the local deactivation marker, then re- restores from the
        seller's signed list (same chain as the start-up auto-restore).  Lets
        a customer who reformatted - or who deactivated and changed their
        mind - recover a licence this PC already held, without a key.
        """
        problem = self._guard_configuration_problem()
        if problem:
            self.logger.error(
                "SECURITY: licence restore refused - %s "
                "(code=configuration_corrupted)",
                problem,
            )
            return {
                "ok": False,
                "licensed": False,
                "unlocked": False,
                "trusted": False,
                "code": "configuration_corrupted",
                "reason": f"the licence configuration is corrupted - {problem}",
            }
        try:
            result = self._guard.restore_from_ledger()
        except Exception as exc:
            self.logger.error("licence: msguard restore failed: %s", exc)
            return {"ok": False, "licensed": False, "code": "error", "reason": str(exc)}
        if result.get("licensed"):
            self.logger.info(
                "licence: restored key=%s pc=%s expires=%s",
                result.get("key_hint") or "-",
                result.get("pc_short") or "-",
                result.get("expiry") or "lifetime",
            )
        else:
            self.logger.warning(
                "licence: restore refused code=%s reason=%s",
                result.get("code"),
                result.get("reason"),
            )
        result["summary"] = self._guard.summary(result)
        return result

    def check_guard(self) -> Dict[str, Any]:
        """Re-read the signed licence list now (*Check again*).

        This is the **strict** path: one live fetch of the seller's list
        (bypassing every cache - :meth:`Guard.refresh_online`), so Revoke /
        Delete in the key maker reaches this PC on the next click.  A final
        refusal also deletes the sealed record here, which locks the window
        until a valid key is entered.
        """
        try:
            verdict = self._guard.refresh_online()
        except Exception as exc:
            self.logger.warning("licence: msguard online check failed: %s", exc)
            return self._guard_state({
                "licensed": False,
                "code": "offline",
                "reason": "the licence could not be checked online - "
                          "connect to the internet and press Check again",
            })
        if not isinstance(verdict, dict):
            return self.get_guard_state(check_online=False)
        return self._guard_state(verdict)

    def deactivate_guard(self) -> Dict[str, Any]:
        """Forget this PC's activation (so the seller can move the key)."""
        try:
            self._guard.deactivate()
        except Exception as exc:
            self.logger.error("licence: msguard deactivation failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        marker = os.path.join(
            str(self.folders.get("state") or ""), "deactivated.flag"
        )
        if not os.path.isfile(marker):
            self.logger.warning(
                "licence: deactivation marker not found at %s", marker
            )
        monitor = self._guard_monitor
        if monitor is not None:
            try:
                monitor.stop()
            except Exception:
                pass
        self._guard_monitor = None
        return {"ok": True}

    def copy_pc_id(self) -> Dict[str, Any]:
        """The PC ID to send the seller (the activation window shows the same)."""
        display = self._guard.pc_id_display
        return {
            "ok": bool(display),
            "pc_id": display,
            "pc_id_short": display[-12:] if display else "",
        }

    def guard_gate(self) -> str:
        """Why a run may not start under msguard (``""`` = go ahead).

        Local only: the online verdict is already sealed in ``state/guard.bin``
        by the start-up check and the monitor, so pressing RUN never waits on
        GitHub - and a cached *revoked* refuses here too.
        """
        # A broken / missing licence core must block RUN even when the local
        # Guard would answer "unlocked" (it cannot verify anything without a
        # public key).
        problem = self._guard_configuration_problem()
        if problem:
            self.logger.error(
                "SECURITY: licence gate blocked - %s (code=configuration_corrupted)",
                problem,
            )
            return (
                "licence problem - the licence configuration is corrupted "
                "(configuration_corrupted)"
            )
        # The exact same decorated verdict the Licence card reads (state,
        # reason, lock_reason) — only with check_online=False so RUN never
        # waits on GitHub.  Two different paths used to let the card say
        # "licence is valid" while this gate saw a damaged local record.
        status = self.get_guard_state(check_online=False)
        if not isinstance(status, dict):
            self.logger.error(
                "SECURITY: licence gate returned a malformed verdict "
                "code=configuration_corrupted"
            )
            return (
                "licence problem - the licence check could not run "
                "(configuration_corrupted)"
            )
        if status.get("code") in ("error", "configuration_corrupted"):
            # Fail **closed**: a verifier that raises is a broken or tampered
            # build, and skipping the gate here would hand the collector to any
            # build that patches one function.
            self.logger.error(
                "SECURITY: licence gate failed code=configuration_corrupted (%s)",
                status.get("reason"),
            )
            return (
                "licence problem - the licence check could not run "
                "(configuration_corrupted)"
            )
        if status.get("trusted") or status.get("licensed") or status.get("unlocked"):
            return ""
        reason = str(
            status.get("reason") or status.get("lock_reason") or "the licence is not valid"
        ).strip()
        return f"licence problem - {reason}"

    def guard_startup_check(self) -> bool:
        """The strict licence verdict, taken **silently** at start-up.

        Same one online check the old pre-window gate made, minus the popup:
        the result is reported back so ``main()`` can log it, and the page reads
        the same sealed verdict through :meth:`get_guard_state` and draws its
        own activation overlay when this PC is not licensed.  ``True`` means
        licensed.

        **Fail closed.**  A shipped build whose licence core is missing,
        unreadable or raising is a broken / tampered build, not a customer who
        deserves free access, so the answer is ``False`` (and the log carries
        ``code=configuration_corrupted``).  Only an explicitly authorised local
        developer workspace - one that never shipped ``client_guard`` /
        ``msguard`` - runs unlocked.

        The check is always **live** (the seller's signed list, fetched now):
        a key revoked / deleted while the app was closed must be caught before
        the window shows a single chat.  When the answer is final the verifier
        also deletes the sealed record (``purged``), so nothing cached can let
        the next start slip through.
        """
        problem = self._guard_configuration_problem()
        if problem:
            self.logger.error(
                "SECURITY: licence configuration corrupted - %s "
                "(code=configuration_corrupted); failing closed",
                problem,
            )
            return False
        if not self._guard_configured():
            self.logger.info("licence: msguard not configured - running unlocked")
            return True
        try:
            verdict = self._guard.status(check_online=True)
        except Exception as exc:
            # A raising verifier in an active build means the module was
            # patched or is corrupt: fail closed instead of unlocking.
            self.logger.error(
                "SECURITY: licence startup check failed "
                "code=configuration_corrupted (%s); failing closed",
                exc,
            )
            return False
        if not isinstance(verdict, dict):
            self.logger.error(
                "SECURITY: licence startup check returned a malformed verdict "
                "code=configuration_corrupted; failing closed"
            )
            return False
        if verdict.get("licensed"):
            if (
                self._require_online()
                and str(verdict.get("online") or "") == "offline"
            ):
                self.logger.warning(
                    "licence: require_online refused an offline verdict - "
                    "the activation screen stays up"
                )
                return False
            self.logger.info("licence: %s", self._guard.summary(verdict))
            return True
        if verdict.get("purged"):
            self.logger.warning(
                "licence: the activation record was deleted from this PC (%s)",
                verdict.get("code"),
            )
        self.logger.warning(
            "licence: not licensed code=%s reason=%s - the app window opens "
            "with the activation screen",
            verdict.get("code"),
            verdict.get("reason"),
        )
        return False

    def guard_startup_gate(self) -> bool:
        """The strict gate that runs **before the window exists**.

        One online check, then the activation window when this PC has no valid
        licence.  ``True`` = the app may open.

        Like :meth:`guard_startup_check` this **fails closed**: a missing or
        raising licence core in a shipped build answers ``False`` with
        ``code=configuration_corrupted``.  Only an explicitly authorised local
        development workspace (no shipped licence modules) opens unlocked.
        """
        problem = self._guard_configuration_problem()
        if problem:
            self.logger.error(
                "SECURITY: licence configuration corrupted - %s "
                "(code=configuration_corrupted); failing closed",
                problem,
            )
            return False
        if not self._guard_configured():
            self.logger.info("licence: msguard not configured - running unlocked")
            return True
        try:
            verdict = self._guard.status(check_online=True)
        except Exception as exc:
            self.logger.error(
                "SECURITY: licence startup check failed "
                "code=configuration_corrupted (%s); failing closed",
                exc,
            )
            return False
        if not isinstance(verdict, dict):
            self.logger.error(
                "SECURITY: licence startup check returned a malformed verdict "
                "code=configuration_corrupted; failing closed"
            )
            return False
        if verdict.get("licensed"):
            self.logger.info("licence: %s", self._guard.summary(verdict))
            return True
        self.logger.warning(
            "licence: not licensed code=%s reason=%s",
            verdict.get("code"),
            verdict.get("reason"),
        )
        try:
            from client_guard.ui import prompt_activation

            final = prompt_activation(self._guard, logger=self.logger)
        except Exception as exc:  # no display / tkinter missing
            self.logger.error("licence: activation window failed: %s", exc)
            # A source run under a Python built without Tk (some pyenv /
            # Windows-Store builds) cannot draw the activation window, and the
            # console fallback below is easy to mistake for the app's fault.
            # Say exactly what is wrong and what to run instead.
            if isinstance(exc, ImportError) and "tkinter" in str(exc).lower():
                self.logger.error(
                    "licence: this Python has no tkinter, so the activation "
                    "window cannot open. Run the app with a Tk-enabled "
                    "interpreter (e.g. `py -3.12 main_web.py`) or use the "
                    "installed OrderCart.exe, which bundles Tk."
                )
            return False
        if final.get("licensed"):
            self.logger.info("licence: activated - %s", self._guard.summary(final))
            return True
        self.logger.warning(
            "licence: activation not completed (code=%s) - the app stays closed",
            final.get("code"),
        )
        return False

    def start_guard_monitor(self) -> None:
        """Re-check the licence every 30 minutes while the app is open."""
        if self._guard_monitor is not None or not self._guard_configured():
            return
        if self._guard_configuration_problem():
            # A broken licence core is already refused by guard_gate(); polling
            # it would only repeat the same corrupted answer.
            return
        monitor = GuardMonitor(
            self._guard,
            on_change=self._on_guard_change,
            logger=self.logger,
            # Layer 4: between licence ticks, re-verify one random pinned
            # asset so a file swapped in while the app runs is caught.  The
            # failure surfaces through the same licence verdict (tampered),
            # never as a raw path or diagnostic in the log.
            integrity_fn=Api._integrity_spot_check,
        )
        if monitor.start():
            self._guard_monitor = monitor
            self.logger.info(
                "licence: monitor started (%d min)", int(monitor.interval // 60)
            )

    def _on_guard_change(self, verdict: Any) -> None:
        """A licence that changed under a running app: stop the run, say why."""
        if not isinstance(verdict, dict):
            return
        message = self._guard.summary(verdict)
        self.logger.warning("licence: changed while running - %s", message)
        try:
            self._emit_log(f"LICENCE: {message}")
        except Exception:
            pass
        if verdict.get("licensed") or verdict.get("unlocked"):
            return
        if self._running.is_set():
            try:
                self._control.request_stop()
            except Exception:
                pass
            self.logger.warning("licence: run stopped because %s", verdict.get("code"))
            try:
                self._emit_log(
                    "ERROR: the run was stopped - "
                    f"{verdict.get('reason') or 'the licence is no longer valid'}"
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # First-run setup (WebView2 / Docker / WAHA)
    # ------------------------------------------------------------------
    def get_setup_status(self) -> Dict[str, Any]:
        """What is missing on this machine (see :mod:`setup_check`).

        Probes are bounded by short timeouts so the UI never freezes; every
        failure simply reads as "missing".
        """
        import setup_check

        status = setup_check.environment_status(self.data_dir, self.config)
        return status

    def run_setup_install(self) -> Dict[str, Any]:
        """Start the WhatsApp transport's installer, if it has one.

        ``neonize`` is a Python package bundled with the app, so there is no
        console installer: in a source checkout the seller installs it with
        pip, and a release already carries it.
        """
        if self._wa_provider() == "neonize":
            message = (
                "neonize runs in-process and ships with OrderCart — there is "
                "nothing to install here. In a source checkout run "
                "`py -3.12 -m pip install neonize`."
            )
            self._emit_log("Setup: " + message)
            return {"ok": False, "error": message, "provider": "neonize"}

        import setup_check

        result = setup_check.launch_engine_setup(ROOT)
        if result.get("ok"):
            self.logger.info(
                "event=setup_install_started script=%s", result.get("script")
            )
            self._emit_log(
                "Setup: a console window opened — finish the steps there, "
                "then press Check again."
            )
        else:
            self.logger.error(
                "event=setup_install_failed error=%s", result.get("error")
            )
            self._emit_log("Setup could not start: %s" % result.get("error"))
        return result

    def get_runtime_health(self) -> Dict[str, Any]:
        """WhatsApp transport state *right now* — the dashboard badge.

        Installation is a one-time question; a Docker Desktop the seller closed
        must not bring the first-run wizard back.  ``neonize`` answers from the
        local session registry (no server, no Docker); the WAHA fallback keeps
        its one-ping probe.
        """
        import setup_check

        try:
            if self._wa_provider() == "neonize":
                return setup_check.runtime_health(
                    self.config, state_dir=self.folders["state"]
                )
            return setup_check.runtime_health(self.config)
        except Exception as exc:  # pragma: no cover - probes never raise
            return {"online": False, "waha": False, "docker": False,
                    "provider": self._wa_provider(), "base_url": "", "error": str(exc)}

    def start_engine(self) -> Dict[str, Any]:
        """Dashboard "Start Engine": reconnect the in-process accounts.

        With ``neonize`` there is no container to start — the sessions live in
        this process, so the button re-opens every ticked account's socket
        instead (a rapid way to retry after the laptop slept).
        """
        if self._wa_provider() == "neonize":
            started = []
            for account in self._enabled_accounts():
                try:
                    session = self._neon_client(account["name"]).session
                    session.start()
                    started.append(account["name"])
                except Exception as exc:  # pragma: no cover - best effort
                    self.logger.warning(
                        "neonize: could not reconnect %s: %s",
                        account["name"], exc,
                    )
            message = (
                "WhatsApp runs in-process — reconnecting %d account(s)."
                % len(started)
                if started else
                "WhatsApp runs in-process — no account is ticked to connect."
            )
            self._emit_log("● " + message)
            return {"ok": bool(started), "action": "neonize_reconnect",
                    "message": message, "accounts": started}

        import setup_check

        result = setup_check.start_engine()
        self.logger.info(
            "event=engine_start ok=%s action=%s container=%s",
            result.get("ok"), result.get("action"), result.get("container"),
        )
        if result.get("ok"):
            self._emit_log("● " + str(result.get("message")
                                       or "WhatsApp engine starting — press Reconnect in a moment."))
        else:
            self._emit_log("WARN: could not start the engine: %s"
                           % (result.get("error") or "unknown error"))
        return result

    def mark_setup_done(self) -> Dict[str, Any]:
        """Remember that the wizard was handled, so it never opens again.

        Two records, on purpose: the ``state/setup_complete.json`` marker and
        the ``setup.first_time_setup_completed`` flag in ``config.yaml``.  The
        flag is what a deleted ``state/`` folder cannot take away.
        """
        import setup_check

        # waha-setup.ps1 writes the real port and the generated API key into
        # config.yaml while this app is already running — pick them up so the
        # very first run works without a restart.
        self._reload_config()
        try:
            path = setup_check.mark_setup_done(self.data_dir)
        except Exception as exc:  # pragma: no cover - disk failure
            return {"ok": False, "error": str(exc)}
        self.config.setdefault("setup", {})
        if isinstance(self.config["setup"], dict):
            self.config["setup"]["first_time_setup_completed"] = True
        self._persist_config(setup={"first_time_setup_completed": True})
        self.logger.info("event=setup_complete marker=%s", path)
        return {"ok": True, "marker": path, "first_time_setup_completed": True}

    def open_download_page(self, which: Any = "docker") -> Dict[str, Any]:
        """Open the download page for a component the seller must install."""
        import setup_check

        pages = {
            "webview2": setup_check.WEBVIEW2_DOWNLOAD,
            "docker": setup_check.DOCKER_DOWNLOAD,
        }
        url = pages.get(str(which or "").strip().lower())
        if not url:
            return {"ok": False, "error": "unknown component"}
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception as exc:  # pragma: no cover - no browser
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "url": url}

    # ------------------------------------------------------------------
    # WhatsApp accounts (one account = one WAHA session)
    # ------------------------------------------------------------------
    def _configured_accounts(self) -> List[Dict[str, Any]]:
        """The WhatsApp accounts the seller wants to collect from.

        Normalised to ``[{"name", "label", "enabled"}]``.  A config without
        the ``accounts`` list keeps working: it means the single
        ``session_name`` account.  An **explicit** list is authoritative even
        when it is empty — the account list is live WAHA data, so
        ``accounts: []`` means "the seller has no session left" (every one was
        deleted in WhatsApp), not "fall back to the old name".
        """
        api_cfg = (self.config.get("whatsapp_api", {}) or {})
        raw = api_cfg.get("accounts")
        legacy = not isinstance(raw, list)
        accounts: List[Dict[str, Any]] = []
        seen = set()
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, str):
                item = {"name": item}
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            label = str(item.get("label") or name).strip() or name
            accounts.append({
                "name": name,
                "label": label,
                "enabled": bool(item.get("enabled", True)),
            })
        if not accounts and legacy:
            name = str(api_cfg.get("session_name") or "default").strip() or "default"
            accounts.append({"name": name, "label": name, "enabled": True})
        return accounts

    def _enabled_accounts(self) -> List[Dict[str, Any]]:
        """Only the accounts the seller ticked."""
        return [a for a in self._configured_accounts() if a.get("enabled")]

    def _wa_provider(self) -> str:
        """The configured transport: ``neonize`` (in-process) or ``waha``."""
        api_cfg = (self.config.get("whatsapp_api", {}) or {})
        # New installs use the in-process transport; an old config without the
        # key keeps the WAHA fallback it was written for.
        return str(api_cfg.get("provider") or "neonize").strip().lower()

    def _neon_client(self, session_name: Optional[str] = None):
        """A neonize adapter bound to the app's state directory."""
        from whatsapp.neonize_client import NeonizeClient

        return NeonizeClient.from_config(
            self.config,
            session_name=session_name,
            state_dir=self.folders["state"],
            log=self.logger,
        )

    def _on_neon_linked(self, name: str) -> None:
        """Push a pair/connect event to the QR modal (runs on a worker thread)."""
        self.logger.info("event=account_linked name=%s", name)
        self._js(f"onWhatsAppLinked({json.dumps(str(name or ''))})")

    def _neon_account_qr(self, name: str) -> Dict[str, Any]:
        """Show the pairing QR for one neonize account.

        The connection runs on a background thread (``NewClient.connect`` is a
        blocking Go call), so this only waits for the first pairing payload.
        """
        from whatsapp.neonize_client import (
            get_session,
            qr_png_data_url,
            set_linked_listener,
        )

        # ConnectedEv / PairStatus(SUCCESS) can fire after this HTTP-style call
        # returned, so the modal learns about the pair without polling.
        set_linked_listener(self._on_neon_linked)

        def linked() -> Dict[str, Any]:
            return {
                "ok": False,
                "session": name,
                "status": "WORKING",
                "linked": True,
                "error": "this account has no QR code — it is probably linked already.",
            }

        def wait_for_pairing(timeout: float) -> Any:
            """Wait for a QR *or* a successful login, whichever lands first.

            Waiting for ``connected`` first was the old bug: a fresh pairing
            has no connected event until the phone scans, so every first QR
            call sat there for ten seconds and looked frozen.
            """
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if session.logged_in.is_set():
                    return "LINKED"
                if session.last_qr and session.status == "SCAN_QR_CODE":
                    return session.last_qr
                time.sleep(0.2)
            return b""

        session = get_session(name, self.folders["state"], self.logger)
        info = session.store.get_account(name)
        if session.logged_in.is_set() or str(info.get("status") or "") == "WORKING":
            return linked()

        # The pairing code rotates every ~20 s.  The UI refreshes this image on
        # a timer, so hand back the newest payload immediately instead of
        # paying a connect wait on every refresh.  A code older than ~40 s is
        # expired — showing it again is why a scan sometimes did nothing.
        now = time.monotonic()
        age = now - float(getattr(session, "last_qr_at", 0.0) or 0.0)
        # A pairing frame is only good for qr_expires_in seconds.  Serving a
        # cached frame past that window painted a code the phone could no
        # longer scan, then the next status poll flipped it to "expired".
        expires_in = float(getattr(session, "qr_expires_in", 20.0) or 20.0)
        live_for = max(1.0, expires_in - 2.0)
        cached = (
            session.last_qr
            and session.status == "SCAN_QR_CODE"
            and session.thread is not None
            and session.thread.is_alive()
        )
        if cached and age < live_for:
            data_url = qr_png_data_url(session.last_qr)
            if data_url:
                return {
                    "ok": True,
                    "session": name,
                    "data_url": data_url,
                    "state": "waiting_qr",
                    "seconds_left": int(max(0.0, expires_in - age)),
                }
        if cached and age >= live_for:
            # Let the session reconnect with a fresh code instead of serving an
            # image WhatsApp already invalidated.
            session.stop(timeout=5.0)
        if session.status == "ERROR":
            # Pair failure / transport crash: a live thread can be left behind.
            # Reset it before asking for a fresh code, otherwise start() is a
            # no-op and the modal only ever sees the stale error.
            session.stop(timeout=5.0)

        session.start()
        payload = wait_for_pairing(10.0)
        if payload == "LINKED":
            return linked()
        if not payload:
            # A session that expired its code often only comes back after one
            # clean restart.  Give that a second, longer window.
            session.stop(timeout=5.0)
            session.start()
            payload = wait_for_pairing(20.0)
        if payload == "LINKED" or session.logged_in.is_set():
            return linked()
        if not payload:
            detail = str(getattr(session, "last_error", "") or "").strip()
            return {
                "ok": False,
                "session": name,
                "status": session.status,
                "error": (
                    "no QR code arrived — " + detail
                    if detail else
                    "no QR code arrived — check the internet connection and try again."
                ),
            }
        data_url = qr_png_data_url(payload)
        if not data_url:
            return {
                "ok": False,
                "session": name,
                "error": "the QR code could not be drawn — try again.",
            }
        return {
            "ok": True,
            "session": name,
            "data_url": data_url,
            "state": session.qr_state or "waiting_qr",
            "seconds_left": int(expires_in),
        }

    def _neon_linked_session(
        self, name: str, *, timeout: float = 15.0, download_workers: int = 4
    ):
        """Return ``(session, linked)`` after one bounded reconnect attempt.

        The account card learns a paired account is ``WORKING`` by starting its
        session and giving the socket a short time to come up.  A bridge action
        that only looked at ``session.logged_in.is_set()`` reached the *same*
        account in a fresh process (or after a QR refresh stopped the socket)
        with that event still unset, and answered "not linked" although the
        device was paired and its address book was full.  This is the one
        linked check for every neonize caller: start first, wait for a warm
        reconnect, then trust the stored pair as well.
        """
        from whatsapp.neonize_client import get_session

        session = get_session(
            name, self.folders["state"], self.logger,
            download_workers=download_workers,
        )
        if not session.logged_in.is_set():
            session.start()
            if not session.logged_in.is_set():
                # A paired phone can be slow to answer; never wait for a QR
                # scan here.  Fakes without a socket just stay unlinked.
                wait_connected = getattr(session, "wait_connected", None)
                if callable(wait_connected):
                    wait_connected(timeout)
                connected = getattr(session, "connected", None)
                if connected is not None and connected.is_set():
                    wait_logged_in = getattr(session, "wait_logged_in", None)
                    if callable(wait_logged_in):
                        wait_logged_in(5.0)
        store = getattr(session, "store", None)
        get_account = getattr(store, "get_account", None)
        info = get_account(name) or {} if callable(get_account) else {}
        linked = bool(
            session.logged_in.is_set()
            or str(info.get("status") or "") == "WORKING"
        )
        return session, linked

    def _neon_session_statuses(
        self, required: Optional[Iterable[str]] = None
    ) -> Dict[str, str]:
        """Live status of every neonize account, keyed by name.

        An account that has never been paired only reaches ``SCAN_QR_CODE``
        after its QR was scanned, so the run reports it instead of silently
        skipping a typo'd name.  A short connect attempt keeps the run from
        blocking forever when the PC is offline.
        """
        try:
            workers = int((self.config.get("processing", {}) or {}).get("ocr_workers") or 4)
        except (TypeError, ValueError):
            workers = 4
        names = [str(n) for n in (required or []) if str(n).strip()]
        if not names:
            names = [a["name"] for a in self._enabled_accounts()]
        statuses: Dict[str, str] = {}
        for name in names:
            try:
                session, linked = self._neon_linked_session(
                    name, download_workers=workers
                )
                info = session.store.get_account(name) or {}
                status = str(info.get("status") or session.status or "DISCONNECTED")
                if linked and status != "WORKING":
                    status = "WORKING"
                statuses[name] = status or "DISCONNECTED"
            except Exception as exc:
                self.logger.warning("neonize status for %s failed: %s", name, exc)
                statuses[name] = "DISCONNECTED"
        return statuses

    def _session_statuses(
        self, required: Optional[Iterable[str]] = None
    ) -> Dict[str, str]:
        """The live WAHA status of every session, keyed by name.

        ``required`` names are confirmed one by one when the list answer does
        not carry them.  A session that is being **restarted** (the QR button
        restarts an unlinked one) can drop out of a single ``/api/sessions``
        answer for a moment; treating that as "deleted in WAHA" made a run
        skip its only ticked account.  The per-session endpoint settles it.
        """
        if self._wa_provider() == "neonize":
            return self._neon_session_statuses(required)

        from whatsapp.api_client import WhatsAppAPIClient

        try:
            client = WhatsAppAPIClient.from_config(self.config)
        except Exception:
            return {}
        try:
            sessions = client.list_sessions()
            statuses = {
                str(s.get("name") or ""): str(s.get("status") or "")
                for s in sessions
            }
            for name in required or []:
                if statuses.get(name):
                    continue
                try:
                    info = client.get_session(name)
                except Exception:
                    continue          # unknown - never guess from one answer
                if info:
                    statuses[name] = str(info.get("status") or "")
            return statuses
        except Exception:
            return {}
        finally:
            client.close()

    def check_connection(self) -> Dict[str, Any]:
        """Ping the WhatsApp API so the UI can show an offline banner.

        Returns ``{"ok": True, "base_url", "sessions"}`` or
        ``{"ok": False, "base_url", "error"}``.  Never raises.
        """
        base_url = str(
            ((self.config.get("whatsapp_api", {}) or {}).get("base_url") or "")
        )
        if self._wa_provider() == "neonize":
            try:
                client = self._neon_client()
            except Exception as exc:
                return {"ok": False, "base_url": base_url, "error": str(exc)}
            try:
                error = client.check_connection()
                sessions = client.list_sessions()
            except Exception as exc:
                return {"ok": False, "base_url": base_url, "error": str(exc)}
            finally:
                try:
                    client.close()
                except Exception:  # pragma: no cover - best effort
                    pass
            return {
                "ok": not bool(error),
                "base_url": base_url,
                "provider": "neonize",
                "sessions": len(sessions),
                "accounts": sessions,
                **({"error": error} if error else {}),
            }

        from whatsapp.api_client import WhatsAppAPIClient

        try:
            client = WhatsAppAPIClient.from_config(self.config)
        except Exception as exc:
            return {"ok": False, "base_url": base_url, "error": str(exc)}
        try:
            error = client.check_connection()
            if error:
                return {"ok": False, "base_url": base_url, "error": error}
            sessions = client.list_sessions()
        except Exception as exc:
            return {"ok": False, "base_url": base_url, "error": str(exc)}
        finally:
            try:
                client.close()
            except Exception:  # pragma: no cover - best effort
                pass
        return {"ok": True, "base_url": base_url, "sessions": len(sessions)}

    def auto_detect_api(self) -> Dict[str, Any]:
        """Find the local WhatsApp API and fill the Settings fields for the seller.

        A normal seller should never have to type the WAHA URL or the API key.
        This looks for the endpoint in two safe, **local-only** places — the
        Docker container the installer ships (``ordercart-waha``) and a short
        loopback probe (see :mod:`waha_discovery`) — then persists whatever it
        finds to ``config.yaml`` so the next run just works.

        Read-only against the server; never raises.  Returns
        ``{"ok": True, "base_url", "api_key", "sessions", "source"}`` or
        ``{"ok": False, "error"}``.
        """
        import waha_discovery

        api_cfg = (self.config.get("whatsapp_api", {}) or {})
        current_url = str(api_cfg.get("base_url") or "")
        current_key = str(api_cfg.get("api_key") or "")

        try:
            found = waha_discovery.detect(
                current_base_url=current_url,
                current_api_key=current_key,
            )
        except Exception as exc:  # pragma: no cover - defensive
            return {"ok": False, "error": str(exc)}

        if not found.get("found"):
            self._emit_log(
                "Auto-detect: no WhatsApp API found on this machine — "
                "is WAHA running?"
            )
            return {"ok": False, "error": found.get("error") or "No WhatsApp API found."}

        base_url = str(found.get("base_url") or "").rstrip("/")
        api_key = str(found.get("api_key") or "")

        # Confirm the winner and count the sessions through the real client (the
        # probe only proved reachability).  A wrong key surfaces here as an error.
        sessions = 0
        try:
            from whatsapp.api_client import WhatsAppAPIClient

            probe_cfg = {
                "whatsapp_api": {
                    "provider": api_cfg.get("provider", "waha"),
                    "base_url": base_url,
                    "api_key": api_key,
                },
            }
            client = WhatsAppAPIClient.from_config(probe_cfg)
            try:
                sessions = len(client.list_sessions())
            finally:
                client.close()
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Found {base_url} but could not list sessions: {exc}",
            }

        # Persist the winner (container key is ground truth; config/probe keep
        # the key the seller already had).
        self.config.setdefault("whatsapp_api", {})
        self.config["whatsapp_api"]["base_url"] = base_url
        self.config["whatsapp_api"]["api_key"] = api_key
        self._persist_config(base_url=base_url, api_key=api_key)

        source = str(found.get("source") or "probe")
        self._emit_log(
            f"Auto-detect: connected to {base_url} ({sessions} account"
            f"{'' if sessions == 1 else 's'}) — saved to config.yaml"
        )
        self.logger.info(
            "Auto-detected WhatsApp API at %s (source=%s, sessions=%d)",
            base_url, source, sessions,
        )
        return {
            "ok": True,
            "base_url": base_url,
            # The Settings field only needs to know *that* a key was found, so
            # the bridge answers with the mask instead of the secret.
            "api_key": _mask_api_key(api_key),
            "sessions": sessions,
            "source": source,
        }

    # ------------------------------------------------------------------
    # Online updates (GitHub)
    # ------------------------------------------------------------------
    #: A successful check is reused for an hour; the Settings button forces one.
    _UPDATE_TTL_SECONDS = 3600

    def _update_config(self) -> Dict[str, Any]:
        """The ``update:`` block of config.yaml, defaults filled in."""
        cfg = self.config.get("update") or {}
        if not isinstance(cfg, dict):
            cfg = {}
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "repo": str(cfg.get("repo") or "Annku-z00/OrderCart").strip(),
            "branch": str(cfg.get("branch") or "main").strip() or "main",
            "check_on_start": bool(cfg.get("check_on_start", True)),
            # Task 1.3 (consent gate): the default is OFF.  A check only ever
            # announces an update; nothing is downloaded, replaced or restarted
            # without the seller's explicit click (or an explicit opt-in here).
            "auto_install": bool(cfg.get("auto_install", False)),
            "auto_check_hours": self._auto_check_hours(cfg),
        }

    @staticmethod
    def _auto_check_hours(cfg: Dict[str, Any]) -> float:
        """Re-check interval in hours, clamped to a sane range.

        A typo in config.yaml must not turn into a request storm against the
        GitHub API (60 unauthenticated calls per hour per IP), so anything
        below 15 minutes is raised to 15 minutes and anything above a day is
        capped at a day.
        """
        try:
            hours = float(cfg.get("auto_check_hours", 6) or 6)
        except (TypeError, ValueError):
            hours = 6.0
        return min(24.0, max(0.25, hours))

    def _push_update(self, payload: Dict[str, Any]) -> None:
        """setUpdateInfo({...}) — the update modal + Settings card read this."""
        self._js(f"setUpdateInfo({json.dumps(payload)})")

    def _release_flow(self):
        """The permission-gated background update flow (created lazily)."""
        if self._update_flow is None:
            from update_flow import UpdateFlow

            self._update_flow = UpdateFlow(
                checker=lambda **kwargs: check_release_update(
                    repo=UPDATE_REPO, current=APP_VERSION, root=ROOT
                ),
                on_result=self._push_update,
                on_state=lambda state: self._push_release_state(**state),
                on_progress=self._push_download_progress,
                log=self.logger,
            )
        return self._update_flow

    def authorize_release_update(self) -> Dict[str, Any]:
        """The UI's explicit permission for a one-click install."""
        self._release_flow().grant("ui")
        return self.start_release_update()

    def deny_release_update(self) -> Dict[str, Any]:
        """Refuse an install (used when the seller cancels the dialog)."""
        self._release_flow().deny("ui")
        return {"ok": True, "permission": False}

    def start_release_download(self) -> Dict[str, Any]:
        """Explicitly download + verify the announced release in background.

        A metadata check never starts this; the UI's Download button does.
        Progress arrives through phase/download events pushed to the page.
        """
        info = self._pending_release or self._release_cache
        if not info:
            return {"ok": False, "error": "No update has been checked yet."}
        flow = self._release_flow()
        result = flow.start_download(
            info,
            stager=lambda release, root, progress=None: stage_update(
                release, root, progress=progress
            ),
            root=ROOT,
            busy=self._running.is_set(),
        )
        if result.get("ok"):
            self.logger.info(
                "event=release_update_download_started version=%s",
                info.get("latest"),
            )
        return result

    def cancel_release_download(self) -> Dict[str, Any]:
        """Cancel the background download and discard its staging folder."""
        result = self._release_flow().cancel()
        if result.get("ok"):
            self.logger.info("event=release_update_download_cancelled")
        return result

    def check_updates(self, force: Any = False) -> Dict[str, Any]:
        """Check GitHub for a newer commit (cached, never raises).

        ``force`` comes from JavaScript, so it is normalised rather than
        trusted.  A disabled check answers ``{"ok": False, "disabled": True}``
        so the UI can stay quiet.
        """
        cfg = self._update_config()
        if not cfg["enabled"]:
            return {"ok": False, "disabled": True, "version": APP_VERSION}

        now = time.time()
        if (
            not bool(force)
            and self._update_cache is not None
            and (now - self._update_checked_at) < self._UPDATE_TTL_SECONDS
        ):
            return self._update_cache

        with self._update_lock:
            # Another caller may have finished the check while we waited.
            if not bool(force) and self._update_cache is not None:
                return self._update_cache
            result = check_for_update(
                repo=cfg["repo"], branch=cfg["branch"], root=ROOT
            )
            result["version"] = APP_VERSION
            self._update_cache = result
            self._update_checked_at = time.time()

        if not result.get("ok"):
            self.logger.warning(
                "event=update_check_failed error=%s", result.get("error")
            )
        elif result.get("update_available"):
            self.logger.info(
                "event=update_available current=%s latest=%s branch=%s",
                result.get("current_short") or "?",
                result.get("latest_short") or "?",
                result.get("branch"),
            )
        else:
            self.logger.info(
                "event=update_check_up_to_date current=%s",
                result.get("current_short") or "?",
            )

        self._push_update(result)
        return result

    def apply_update(self) -> Dict[str, Any]:
        """Update now: ``git pull --ff-only`` when this folder is a clone."""
        if self._running.is_set():
            return {
                "ok": False,
                "error": "Stop the current run before updating.",
            }
        cfg = self._update_config()
        result = apply_git_update(root=ROOT, branch=cfg["branch"])
        if result.get("ok"):
            self.logger.info("event=update_applied branch=%s", cfg["branch"])
            self._emit_log(
                "Update downloaded - close and reopen OrderCart to use it."
            )
        else:
            self.logger.warning(
                "event=update_failed error=%s", result.get("error")
            )
        return result

    def open_repo(self) -> Dict[str, Any]:
        """Open the project page (the download link for a built copy)."""
        url = "https://github.com/" + self._update_config()["repo"]
        try:
            os.startfile(url)  # type: ignore[attr-defined]
        except Exception:
            import webbrowser

            webbrowser.open(url)
        return {"ok": True, "url": url}

    # ------------------------------------------------------------------
    # GitHub Releases channel (portable build)
    # ------------------------------------------------------------------
    def check_release_updates(self, manual: Any = False) -> Dict[str, Any]:
        """Start a GitHub Releases check in a background thread.

        The bridge call returns immediately (the UI shows "checking…"); the
        answer arrives through ``setUpdateInfo(...)``.  A cached answer is
        reused for an hour unless the Settings button forces a fresh check, and
        two simultaneous callers (the window's loaded event + the page's own
        startup call) share one request.
        """
        manual = bool(manual)
        cfg = self._update_config()
        if not cfg["enabled"]:
            return {
                "ok": False,
                "disabled": True,
                "release": True,
                "version": APP_VERSION,
                "repo": UPDATE_REPO,
                "url": releases_url(UPDATE_REPO),
            }
        if not manual and not cfg["check_on_start"]:
            return {
                "ok": False,
                "skipped": True,
                "release": True,
                "version": APP_VERSION,
                "repo": UPDATE_REPO,
                "url": releases_url(UPDATE_REPO),
            }

        now = time.time()
        with self._release_lock:
            if (
                not manual
                and self._release_cache is not None
                and (now - self._release_checked_at) < self._UPDATE_TTL_SECONDS
            ):
                return self._release_cache
            if self._release_checking:
                return {
                    "ok": True,
                    "started": False,
                    "checking": True,
                    "release": True,
                    "version": APP_VERSION,
                    "repo": UPDATE_REPO,
                    "url": releases_url(UPDATE_REPO),
                }
            self._release_checking = True

        thread = threading.Thread(
            target=self._release_check_worker,
            name="release-update-check",
            daemon=True,
        )
        self._release_check_thread = thread
        thread.start()
        return {
            "ok": True,
            "started": True,
            "checking": True,
            "release": True,
            "version": APP_VERSION,
            "repo": UPDATE_REPO,
            "url": releases_url(UPDATE_REPO),
        }

    def _release_check_worker(self) -> None:
        """Fetch the latest release and push the answer into the UI."""
        try:
            result = check_release_update(
                repo=UPDATE_REPO, current=APP_VERSION, root=ROOT
            )
        except Exception as exc:  # check_release_update never raises by design
            result = {
                "ok": False,
                "release": True,
                "version": APP_VERSION,
                "repo": UPDATE_REPO,
                "url": releases_url(UPDATE_REPO),
                "error": f"{type(exc).__name__}: {exc}",
            }
        result["release"] = True
        result["version"] = APP_VERSION
        result.setdefault("repo", UPDATE_REPO)
        result.setdefault("url", releases_url(UPDATE_REPO))

        with self._release_lock:
            self._release_cache = result
            self._release_checked_at = time.time()
            self._release_checking = False
        self._pending_release = (
            result
            if result.get("ok") and result.get("update_available")
            else None
        )

        if not result.get("ok"):
            self.logger.warning(
                "event=release_update_check_failed error=%s",
                result.get("error"),
            )
            self._emit_log(
                "WARN: update check — " + str(result.get("error") or "unknown error")
            )
        elif result.get("update_available"):
            self.logger.info(
                "event=release_update_available current=%s latest=%s",
                APP_VERSION,
                result.get("latest"),
            )
            self._emit_log(
                "Update available: v" + str(result.get("latest")) +
                " — open the update dialog to install it."
            )
        else:
            self.logger.info(
                "event=release_update_up_to_date current=%s latest=%s",
                APP_VERSION,
                result.get("latest"),
            )
            self._emit_log("● OrderCart is up to date (" + APP_VERSION + ").")

        self._push_update(result)

        # The customer installs the app once and never updates it by hand: a
        # newer release is downloaded, verified and installed automatically.
        # This is the ONLY background caller of the install path, and it goes
        # through the same UpdateFlow gate as the buttons, so an active OCR
        # batch still wins (the install is retried on the next check instead of
        # interrupting a run).
        if result.get("ok") and result.get("update_available"):
            self._maybe_auto_install(result)

    def _maybe_auto_install(self, info: Dict[str, Any]) -> None:
        """Start the verified download + install without a click.

        Only when the seller has explicitly opted in (``update.auto_install``
        defaults to False — Task 1.3), only for a release this build can
        actually install (``can_update``), never twice for the same version,
        and never while a batch is running or another update is applying.
        The install still goes through the shared install lock, so the auto
        path and the manual Install button can never run two swap scripts.
        A failure is logged and left alone: the next check retries, and the
        Settings buttons stay available as the manual fallback.
        """
        cfg = self._update_config()
        if not cfg.get("auto_install"):
            return
        if not info.get("can_update"):
            # A source checkout / a release with no verifiable asset: the
            # manual path (or the Releases page) is the only option.
            return
        version = str(info.get("latest") or "")
        if not version or not is_newer(version, APP_VERSION):
            return
        if self._running.is_set():
            # Never interrupt an OCR batch.  The next check picks it up.
            self.logger.info(
                "event=release_update_auto_deferred version=%s reason=batch_running",
                version,
            )
            return
        with self._release_lock:
            if self._auto_install_version == version:
                return  # already started for this release
            if (
                self._release_update_thread is not None
                and self._release_update_thread.is_alive()
            ):
                return
            if (
                self._release_prefetch_thread is not None
                and self._release_prefetch_thread.is_alive()
            ):
                return
            self._auto_install_version = version
        self.logger.info(
            "event=release_update_auto_install version=%s", version
        )
        self._emit_log(
            "Update v" + version + " found — downloading and installing it "
            "automatically. OrderCart will restart on its own."
        )
        thread = threading.Thread(
            target=self._auto_install_worker,
            args=(info,),
            name="release-update-auto",
            daemon=True,
        )
        self._release_update_thread = thread
        thread.start()

    def _auto_install_worker(self, info: Dict[str, Any]) -> None:
        """Download, verify, then hand off to the normal install worker.

        The worker itself does NOT hold ``_INSTALL_LOCK`` across the handoff:
        ``_release_update_worker`` takes it for the apply, and holding it here
        too would deadlock the RLock-free design (or double-release it).  The
        pre-check below only refuses to START while another install is live.
        """
        version = str(info.get("latest") or "")
        # A non-blocking acquire tells us whether another install owns the
        # AppDir; the worker keeps the lock for the whole handoff and releases
        # it in ``finally`` so a failed stage can never lock the path out.
        if not _INSTALL_LOCK.acquire(blocking=False):
            self.logger.info(
                "event=release_update_auto_deferred version=%s reason=install_lock",
                version,
            )
            with self._release_lock:
                self._auto_install_version = ""
            return
        try:
            staged = stage_update(
                info, ROOT, progress=self._push_download_progress
            )
        except Exception as exc:  # pragma: no cover - network/zip failure
            staged = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if not staged.get("ok"):
            error = str(staged.get("error") or "download failed")
            self.logger.warning(
                "event=release_update_auto_failed version=%s error=%s",
                version, error,
            )
            self._emit_log(
                "WARN: automatic update failed — " + error +
                ". Press Download in Settings to retry."
            )
            with self._release_lock:
                # Allow a later check to try again.
                self._auto_install_version = ""
            return
        self.logger.info(
            "event=release_update_auto_verified version=%s sha256=%s",
            version, staged.get("sha256"),
        )
        try:
            # Reuse the exact install path the buttons use: launcher handshake,
            # lock release, restart.  No second implementation to drift.
            self._release_update_worker(info, staged)
        finally:
            _INSTALL_LOCK.release()

    @staticmethod
    def _release_key(info: Dict[str, Any]) -> str:
        """Identity of a staged release (a new asset must be staged again)."""
        return "|".join(
            str(info.get(key) or "")
            for key in ("latest", "asset_name", "asset_url", "sha_url")
        )

    def _push_download_progress(self, received: int, total: int) -> None:
        """The existing progress bridge function, also used while prefetching."""
        self._js(
            f"updateDownloadProgress({json.dumps(int(received))}, "
            f"{json.dumps(int(total))})"
        )

    def _push_release_state(self, **flags: Any) -> None:
        """Re-push the cached release with fresh prepare/install status flags."""
        with self._release_lock:
            base: Dict[str, Any] = dict(
                self._pending_release or self._release_cache or {}
            )
            base.update(flags)
            base["release"] = True
            base["version"] = APP_VERSION
            # Keep both views of the answer in step: check_release_updates()
            # can still answer from its one-hour cache after the download has
            # finished, and that answer must not say "preparing" forever.
            self._release_cache = base
            self._pending_release = (
                base if base.get("ok") and base.get("update_available") else None
            )
        self._push_update(base)

    def _start_release_prefetch(self, info: Dict[str, Any]) -> None:
        """Download + verify the update now, without waiting for a click."""
        key = self._release_key(info)
        with self._release_lock:
            if self._release_staging or (
                self._staged_release is not None and self._staged_key == key
            ):
                return
            self._release_staging = True
            self._release_prefetch_key = key
            self._release_prefetch_done.clear()
        thread = threading.Thread(
            target=self._release_prefetch_worker,
            args=(info,),
            name="release-update-prefetch",
            daemon=True,
        )
        self._release_prefetch_thread = thread
        thread.start()

    def _release_prefetch_worker(self, info: Dict[str, Any]) -> None:
        """Stage the pending release in the background; never apply it."""
        key = self._release_key(info)
        try:
            staged = stage_update(
                info, ROOT, progress=self._push_download_progress
            )
        except Exception as exc:  # pragma: no cover - network/zip failure path
            staged = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        try:
            if not staged.get("ok"):
                error = str(staged.get("error") or "background download failed")
                with self._release_lock:
                    current = self._release_prefetch_key == key
                    if current:
                        self._release_staging = False
                self.logger.warning(
                    "event=release_update_prefetch_failed version=%s error=%s",
                    info.get("latest"),
                    error,
                )
                if current:
                    self._push_release_state(
                        preparing=False,
                        download_ready=False,
                        prepare_error=error,
                    )
                return

            with self._release_lock:
                current = self._release_prefetch_key == key
                if current:
                    self._staged_release = staged
                    self._staged_key = key
                    self._release_staging = False
                else:
                    stale_dir = str(staged.get("update_dir") or "")
            if not current:
                # A newer check superseded this download.
                shutil.rmtree(stale_dir, ignore_errors=True)
                return

            self.logger.info(
                "event=release_update_ready version=%s sha256=%s",
                info.get("latest"),
                staged.get("sha256"),
            )
            self._push_release_state(
                preparing=False, download_ready=True, prepare_error=""
            )
        finally:
            # A click may be waiting for this worker even when it failed.
            self._release_prefetch_done.set()

    def start_release_update(self) -> Dict[str, Any]:
        """Download, verify and stage the pending release, then replace it.

        Returns immediately; progress arrives through ``updateDownloadProgress``
        and a failure through ``updateDownloadFailed``.  On success the app
        hard-exits after spawning the detached replacement script.
        """
        flow = self._release_flow()
        decision = flow.authorize(busy=self._running.is_set())
        if not decision["ok"]:
            return decision
        # Task 1.3: explicit consent is the button click itself (grant above);
        # re-check the gate here so a programmatic call without it is refused.
        info = self._pending_release
        if not info or not info.get("ok") or not info.get("update_available"):
            return {
                "ok": False,
                "error": "No update has been checked yet - press Check now.",
            }
        if info.get("latest") and not is_newer(str(info["latest"]), APP_VERSION):
            return {"ok": False, "error": "OrderCart is already up to date."}
        if not info.get("can_update"):
            return {
                "ok": False,
                "error": str(
                    info.get("note")
                    or "This build cannot self-update - download the release from GitHub."
                ),
                "url": info.get("release_url") or releases_url(UPDATE_REPO),
            }
        if (
            self._release_update_thread is not None
            and self._release_update_thread.is_alive()
        ):
            return {"ok": False, "error": "The update is already installing."}

        # The install action never downloads on demand: only a verified,
        # SHA-256-checked payload that reached "ready" can be applied.
        key = self._release_key(info)
        staged: Optional[Dict[str, Any]] = flow.staged_download()
        with self._release_lock:
            if staged is None and self._staged_release is not None \
                    and self._staged_key == key:
                staged = self._staged_release
                self._staged_release = None
                self._staged_key = ""
        if (
            not staged or not staged.get("ok") or not staged.get("sha256")
            or flow.state().get("phase") not in ("ready", "idle")
        ):
            return {
                "ok": False,
                "download_required": True,
                "error": "Download and verify the update before restarting.",
            }

        # The worker takes the install lock itself (``_release_update_worker``)
        # and releases it when the swap finishes; the caller must NOT hold it
        # across the handoff or the worker would deadlock on its own acquire.
        thread = threading.Thread(
            target=self._release_update_worker,
            args=(info, staged),
            name="release-update-apply",
            daemon=True,
        )
        self._release_update_thread = thread
        thread.start()
        return {
            "ok": True,
            "started": True,
            "ready": True,
            "version": info.get("latest"),
        }

    def _release_update_worker(
        self,
        info: Dict[str, Any],
        staged: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Install a staged release, downloading it first only if necessary.

        The whole apply runs under :data:`updater._INSTALL_LOCK` (Task 1.4):
        the manual Install button and the opt-in auto-install worker share one
        lock, so two PowerShell swap scripts can never run against the same
        AppDir.  ``None`` means another install owns the lock right now.
        """
        if not _INSTALL_LOCK.acquire(blocking=False):
            self.logger.info(
                "event=release_update_deferred version=%s reason=install_lock",
                str(info.get("latest") or ""),
            )
            self._emit_log(
                "WARN: update — another update is already applying; "
                "press Install again when it finishes."
            )
            return None
        try:
            # A worker started BEFORE holding the lock must release it after
            # the apply, or every later install is locked out forever.
            return self._apply_release_update(info, staged)
        finally:
            _INSTALL_LOCK.release()

    def _apply_release_update(
        self,
        info: Dict[str, Any],
        staged: Optional[Dict[str, Any]] = None,
    ) -> None:
        version = str(info.get("latest") or "")
        key = self._release_key(info)

        if staged is None:
            with self._release_lock:
                waiting = (
                    self._release_staging
                    and self._release_prefetch_key == key
                )
            if waiting:
                self.logger.info(
                    "event=release_update_waiting_for_prefetch version=%s", version
                )
                self._release_prefetch_done.wait(180)
                with self._release_lock:
                    if self._staged_release is not None and self._staged_key == key:
                        staged = self._staged_release
                        self._staged_release = None
                        self._staged_key = ""
                    still_staging = (
                        self._release_staging
                        and self._release_prefetch_key == key
                    )
                if staged is None and still_staging:
                    # Never race the prefetch into the same _update_tmp folder:
                    # its verified payload will be ready for the next click.
                    error = (
                        "The background download is still running - "
                        "try Update Now again in a moment."
                    )
                    self.logger.warning(
                        "event=release_update_prefetch_timeout version=%s", version
                    )
                    self._emit_log("WARN: update — " + error)
                    self._js(f"updateDownloadFailed({json.dumps(error)})")
                    return

        if staged is None:
            self.logger.info(
                "event=release_update_downloading version=%s asset=%s",
                version,
                info.get("asset_name"),
            )
            self._js("updateDownloadStarted()")
            staged = stage_update(
                info, ROOT, progress=self._push_download_progress
            )
        else:
            self.logger.info(
                "event=release_update_using_prefetched version=%s", version
            )
        if not staged.get("ok"):
            error = str(staged.get("error") or "download failed")
            self.logger.warning(
                "event=release_update_failed version=%s error=%s",
                version,
                error,
            )
            self._emit_log("WARN: update failed — " + error)
            self._js(f"updateDownloadFailed({json.dumps(error)})")
            return

        self.logger.info(
            "event=release_update_verified version=%s sha256=%s",
            version,
            staged.get("sha256"),
        )
        from whatsapp.neonize_client import close_all

        self._js("updateApplying()")
        # Start the launcher FIRST.  For a read-only AppDir this blocks on the
        # UAC consent dialog; a decline raises here and nothing is stopped.
        # The script then waits for our PID before touching any file.
        try:
            elevate = not app_dir_writable(ROOT)
            if elevate:
                launch_apply_script(
                    str(staged["script"]), os.getpid(), ROOT,
                    str(staged["payload"]), "OrderCart.exe", elevate=True,
                )
            else:
                launch_apply_script(
                    str(staged["script"]), os.getpid(), ROOT,
                    str(staged["payload"]), "OrderCart.exe",
                )
        except Exception as exc:  # pragma: no cover - spawn failure is rare
            error = f"{type(exc).__name__}: {exc}"
            self.logger.warning(
                "event=release_update_spawn_failed version=%s error=%s",
                version,
                error,
            )
            shutil.rmtree(str(staged.get("update_dir") or ""), ignore_errors=True)
            self._emit_log("WARN: update failed — " + error)
            self._js(f"updateDownloadFailed({json.dumps(error)})")
            return

        # Handshake BEFORE the app closes itself: the script validates the
        # staged payload (exe + _internal) and can still bail out (antivirus
        # quarantine, a cleanup, a corrupt extraction).  Exiting before that
        # confirmation used to cost the seller a vanished app with no update.
        # Only a script that logs "payload ok" lets the shutdown proceed; an
        # ERROR line or a timeout keeps the app alive and reports the failure.
        started = wait_for_apply_script(
            str(staged.get("update_dir") or ""),
            shared_secret=str(staged.get("shared_secret") or ""),
        )
        if not started:
            self.logger.warning(
                "event=release_update_script_bailed version=%s", version
            )
            error = (
                "the update could not start (the installer did not confirm "
                "the downloaded files) — OrderCart is still running."
            )
            self._emit_log("WARN: update failed — " + error)
            self._js(f"updateDownloadFailed({json.dumps(error)})")
            return

        # Only after the launcher is ready: release auto-reply and Neonize
        # locks so the detached script can swap the exe and _internal DLLs.
        shutdown = self._release_flow().graceful_shutdown(
            stop_auto_reply=self.stop_auto_reply,
            stop_sessions=close_all,
        )
        self.logger.info(
            "event=release_update_locks_released auto_reply=%s sessions=%s",
            shutdown["auto_reply"], shutdown["sessions"],
        )

        self.logger.info(
            "event=release_update_applying version=%s", version
        )
        self._emit_log(
            "Update " + version + " verified — restarting OrderCart to install it."
        )
        # Let the WebView paint the "restarting" state, then release the exe and
        # every _internal DLL for the detached script.
        time.sleep(0.25)
        terminate_process()

    def open_releases(self) -> Dict[str, Any]:
        """Open the public releases page (the fallback when self-update is off)."""
        url = releases_url(UPDATE_REPO)
        try:
            os.startfile(url)  # type: ignore[attr-defined]
        except Exception:
            import webbrowser

            webbrowser.open(url)
        return {"ok": True, "url": url}

    def get_whatsapp_accounts(self) -> Dict[str, Any]:
        """The account manager: the accounts WhatsApp actually has, live.

        The WAHA session list is the **source of truth**.  Every session's
        status (``WORKING``, ``SCAN_QR_CODE`` …) and the WhatsApp name behind
        it come straight from the server, so the seller sees which accounts
        are ready right now.

        A configured account the server no longer lists was **deleted in
        WAHA**: it is dropped from this answer *and* from ``config.yaml``, so
        the list stays live data instead of a memory of sessions that used to
        exist (and a deleted session cannot come back when the engine is
        offline).  "No longer lists" is confirmed with the per-session
        endpoint first: one ``/api/sessions`` answer can miss a session that is
        being restarted, and that must never delete the seller's ticked
        account.  The engine being **down** is different: ``server_ok`` says
        whether WAHA answered at all, and when it did not, nothing is known —
        the configured list is returned unchanged and the offline badge
        explains why.
        """
        provider = self._wa_provider()
        if provider == "neonize":
            client = self._neon_client()
        else:
            from whatsapp.api_client import WhatsAppAPIClient

            client = WhatsAppAPIClient.from_config(self.config)

        neon_store: Any = None
        neon_contacts_syncing: Any = None
        if provider == "neonize":
            # One shared store: the address-book count is what the account rows
            # report, so an empty book reads as "contacts syncing".
            try:
                from whatsapp.neonize_client import (
                    contacts_syncing_flag,
                    get_store,
                )

                neon_store = get_store(self.folders["state"], self.logger)
                neon_contacts_syncing = contacts_syncing_flag
            except Exception as exc:  # pragma: no cover - defensive
                self.logger.debug("could not open the neonize store: %s", exc)

        api_cfg = (self.config.get("whatsapp_api", {}) or {})
        sessions: List[Dict[str, Any]] = []
        server_ok = False
        try:
            # A status display, not a run: one attempt keeps the first paint
            # fast when Docker Desktop is closed (the badge says it is offline).
            server_ok, sessions = client.list_sessions_checked(retries=0)
        except Exception as exc:
            self.logger.warning("Could not read the WhatsApp sessions: %s", exc)

        try:
            live = {str(s.get("name") or ""): s for s in sessions}
            configured = self._configured_accounts()
            listed = configured
            unsure: Set[str] = set()
            if server_ok and provider != "neonize":
                # Confirm every configured name the list missed: a session
                # that is restarting can drop out of one answer, and a 404
                # from the single-session endpoint is the seller's deletion.
                for account in configured:
                    name = account["name"]
                    if name in live or client is None:
                        continue
                    try:
                        info = client.get_session(name)
                    except Exception:
                        unsure.add(name)    # nothing known - never prune
                        continue
                    if info is None:
                        continue            # confirmed deleted in WAHA
                    live[name] = info
                    sessions.append(info)

                listed = [
                    a for a in configured
                    if a["name"] in live or a["name"] in unsure
                ]
                # The single-account fallback (a config without an ``accounts``
                # list) is exempt: there is nothing in the file to prune, and
                # re-writing such a config on every poll would be noise.
                if (api_cfg.get("accounts") or []) and len(listed) != len(configured):
                    self._prune_account_list(listed, configured)

            accounts: List[Dict[str, Any]] = []
            for account in listed:
                item = dict(account)
                info = live.get(account["name"]) or {}
                item["status"] = str(info.get("status") or "")
                item["me"] = str(info.get("me") or "")
                item["known"] = account["name"] in live
                # The one flag the Dashboard reads: the server answered *and*
                # lists this session.  An unticked account stays live - it is
                # simply not collected from.
                item["live"] = bool(server_ok and account["name"] in live)
                # The single-session check failed: the account is kept (that
                # is not a deletion), it is only unknown right now.
                item["unknown"] = account["name"] in unsure
                if provider == "neonize" and neon_store is not None:
                    # The address book is what names one-to-one chats; when it
                    # is empty the run would MISS every id, so tell the UI the
                    # sync is still landing (see the "Contacts syncing" pill).
                    try:
                        item["contacts"] = neon_store.contacts_count(
                            account["name"]
                        )
                        item["contacts_syncing"] = bool(
                            neon_contacts_syncing(
                                account["name"], self.folders["state"]
                            )
                        )
                    except Exception:
                        item["contacts"] = 0
                        item["contacts_syncing"] = False
                accounts.append(item)

            # A session the server knows but the config does not list yet —
            # the seller can tick it straight away.
            for name, info in live.items():
                if not any(a["name"] == name for a in accounts):
                    accounts.append({
                        "name": name,
                        "label": name,
                        "enabled": False,
                        "status": str(info.get("status") or ""),
                        "me": str(info.get("me") or ""),
                        "known": True,
                        "live": True,
                        "unknown": False,
                    })

            return {
                "accounts": accounts,
                "sessions": sessions,
                "server_ok": server_ok,
                "base_url": api_cfg.get("base_url", ""),
                # Masked, never the plaintext key (see :meth:`get_settings`).
                "api_key": _mask_api_key(api_cfg.get("api_key", "")),
            }
        finally:
            if client is not None:
                client.close()

    def _prune_account_list(
        self,
        kept: List[Dict[str, Any]],
        previous: List[Dict[str, Any]],
    ) -> None:
        """Persist the account list without the sessions WAHA no longer has.

        Called only after the server **answered** and only when the file's
        list actually changed: an account the server does not list was
        deleted in WAHA and can never be collected from, so leaving it in
        ``config.yaml`` would make it reappear as a phantom row the moment
        the engine goes offline.
        """
        kept_names = {a["name"] for a in kept}
        removed = [a["name"] for a in previous if a["name"] not in kept_names]

        api_cfg = self.config.setdefault("whatsapp_api", {})
        api_cfg["accounts"] = kept
        # Keep the single-account default pointing at a real session.
        session_name = str(api_cfg.get("session_name") or "")
        if kept and session_name not in kept_names:
            ticked = [a for a in kept if a.get("enabled")]
            session_name = (ticked[0] if ticked else kept[0])["name"]
            api_cfg["session_name"] = session_name
        self._persist_config(accounts=kept, session_name=session_name)

        self.logger.info(
            "event=accounts_pruned removed=%s kept=%d",
            ",".join(removed) or "-", len(kept),
        )
        self._emit_log(
            "— %d account(s) no longer exist in WhatsApp — removed from the "
            "list: %s —" % (len(removed), ", ".join(removed))
        )

    def add_whatsapp_account(self, name: Any, label: Any = "") -> Dict[str, Any]:
        """Add a WhatsApp account: create it on the server and list it here.

        The server session is created with the configuration the engine needs
        and is started right away, so its QR code is available immediately —
        the seller never has to touch the WAHA dashboard.
        """
        session = str(name or "").strip()
        if not session:
            return {"ok": False, "error": "give the account a session name"}
        title = str(label or "").strip() or session

        from whatsapp.neonize_store import account_name_key
        for account in self._configured_accounts():
            existing = account["name"]
            if existing == session:
                continue  # re-adding the same account only updates its label
            if account_name_key(existing) == account_name_key(session):
                return {
                    "ok": False,
                    "error": (
                        f"an account named {existing!r} already exists — names are "
                        "compared ignoring case and punctuation"
                    ),
                }

        if self._wa_provider() == "neonize":
            client = self._neon_client(session)
        else:
            from whatsapp.api_client import WhatsAppAPIClient

            client = WhatsAppAPIClient.from_config(self.config)
        try:
            created = client.create_session(session)
            if not created:
                return {
                    "ok": False,
                    "error": "WhatsApp could not create the session — try again.",
                }
            client.start_session(session)
            sessions = client.list_sessions()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            try:
                client.close()
            except Exception:
                pass

        # Add it to the list the app keeps.
        accounts = self._configured_accounts()
        previous_config = copy.deepcopy(self.config)
        for account in accounts:
            if account["name"] == session:
                account["label"] = title
                account["enabled"] = True
                break
        else:
            accounts.append({"name": session, "label": title, "enabled": True})
        self.config.setdefault("whatsapp_api", {})
        self.config["whatsapp_api"]["accounts"] = accounts
        if not self._persist_config(accounts=accounts):
            self.config = previous_config
            return {
                "ok": False,
                "error": (
                    "WhatsApp created the session, but config.yaml could not be "
                    "saved. The account list was not changed; try again."
                ),
                "name": session,
                "label": title,
                "accounts": accounts,
            }

        status = ""
        for item in sessions:
            if str(item.get("name") or "") == session:
                status = str(item.get("status") or "")
        return {
            "ok": True,
            "name": session,
            "label": title,
            "status": status,
            "accounts": accounts,
        }

    def delete_whatsapp_account(self, name: Any) -> Dict[str, Any]:
        """Remove one WhatsApp account **for good**.

        Settings used to only splice the row out of the page; the stored neonize
        session survived, so the next 2-second read put it straight back.  This
        stops the account's auto-reply listener, logs the device out, stops the
        socket, deletes the local chat store and the paired-device database, and
        drops the account from ``config.yaml`` — so a fresh read really has
        nothing left to list.  Windows can keep the paired-device SQLite file
        open inside the Go client; those files are journaled and unlinked on the
        next start, before any session opens them again.
        """
        account = str(name or "").strip()
        if not account:
            return {"ok": False, "error": "no account given"}
        if self._running.is_set():
            return {"ok": False, "error": "Stop the current run before removing an account."}

        # A live auto-reply listener belongs to this account.  Stop it first:
        # otherwise it can re-open the session (and its SQLite file) while the
        # removal is trying to unlink the paired-device database.
        with self._auto_reply_lock:
            auto_reply_was_running = account in self._auto_reply_services
        auto_reply_stopped = False
        if auto_reply_was_running:
            try:
                self.stop_auto_reply(account)
                auto_reply_stopped = True
            except Exception as exc:  # pragma: no cover - defensive
                self.logger.warning(
                    "event=auto_reply_stop_before_remove_failed account=%s error=%s",
                    account, exc,
                )

        configured = self._configured_accounts()
        label = next(
            (a.get("label") or account for a in configured if a["name"] == account),
            account,
        )
        provider = self._wa_provider()
        previous_config = copy.deepcopy(self.config)
        detail: Dict[str, Any] = {}
        try:
            if provider == "neonize":
                client = self._neon_client(account)
            else:
                from whatsapp.api_client import WhatsAppAPIClient

                client = WhatsAppAPIClient.from_config(self.config)
            try:
                result_method = getattr(client, "delete_session_result", None)
                if callable(result_method):
                    raw_detail = result_method(account)
                    detail = raw_detail if isinstance(raw_detail, dict) else {}
                    removed = bool(detail.get("ok"))
                else:
                    removed = bool(client.delete_session(account))
            finally:
                try:
                    client.close()
                except Exception:
                    pass
        except Exception as exc:
            self.logger.warning("could not remove the account %s: %s", account, exc)
            return {
                "ok": False,
                "error": str(exc),
                "auto_reply_stopped": auto_reply_stopped,
            }
        if not removed:
            return {
                "ok": False,
                "error": str(
                    detail.get("error")
                    or "the account was not removed — read the account list again and retry."
                ),
                "logout_failed": bool(detail.get("logout_failed")),
                "auto_reply_stopped": auto_reply_stopped,
            }

        kept = [a for a in configured if a["name"] != account]
        ticked = [a for a in kept if a.get("enabled")]
        default_session = ((ticked[0] if ticked else kept[0])["name"] if kept else "default")
        api_cfg = self.config.setdefault("whatsapp_api", {})
        api_cfg["accounts"] = kept
        api_cfg["session_name"] = default_session

        # The removed account must not stay marked for auto reply either.
        ar_section = self.config.setdefault("auto_reply", {})
        raw_marks = ar_section.get("accounts")
        ar_marks = [
            str(item).strip()
            for item in (raw_marks if isinstance(raw_marks, list) else [])
            if str(item).strip() and str(item).strip() != account
        ]
        ar_fields: Dict[str, Any] = {"accounts": ar_marks}
        if not ar_marks and ar_section.get("enabled"):
            ar_section["enabled"] = False
            ar_fields["enabled"] = False
        ar_section["accounts"] = ar_marks
        if not self._persist_config(
            accounts=kept, session_name=default_session, auto_reply=ar_fields
        ):
            self.config = previous_config
            return {
                "ok": False,
                "error": (
                    "the local WhatsApp session was removed, but config.yaml "
                    "could not be saved. The account list was restored; try "
                    "removing it again."
                ),
                "logout_failed": bool(detail.get("logout_failed")),
                "auto_reply_stopped": auto_reply_stopped,
            }

        logout_failed = bool(detail.get("logout_failed"))
        warnings: List[str] = []
        if str(detail.get("warning") or "").strip():
            warnings.append(str(detail.get("warning")).strip())
        if logout_failed and not warnings:
            warnings.append(
                "the local session was removed, but WhatsApp logout failed - "
                "unlink this device on the phone"
            )
        if auto_reply_stopped:
            warnings.append("auto reply for this account was stopped")
        warning = " · ".join(warnings)
        self.logger.info(
            "event=account_deleted name=%s remaining=%d logout_failed=%s deferred=%s",
            account, len(kept), logout_failed, bool(detail.get("deferred_deletion")),
        )
        self._emit_log(
            "— Account '%s' (%s) removed from this PC — %d remaining —"
            % (label, account, len(kept))
        )
        if warning:
            self._emit_log("WARNING: " + warning)
        return {
            "ok": True,
            "name": account,
            "label": label,
            "accounts": kept,
            "logout_failed": logout_failed,
            "auto_reply_stopped": auto_reply_stopped,
            "deferred_deletion": bool(detail.get("deferred_deletion")),
            "warning": warning,
        }

    def get_account_qr(self, session: Any) -> Dict[str, Any]:
        """The WhatsApp QR code for one account, as a PNG data URL.

        The seller scans it with the phone: *WhatsApp → Linked devices → Link
        a device*.  A session that is already linked has no QR — the status
        then says so, and the session is **left alone**: restarting a working
        account used to interrupt it and briefly drop it from
        ``/api/sessions``, which made a run skip it.

        A WhatsApp pairing code only lives for a short while.  When it
        expires the session stops, so a dead session is started again here
        and the fresh code is waited for.

        """
        name = str(session or "").strip()
        if not name:
            return {"ok": False, "error": "no account given"}

        if self._wa_provider() == "neonize":
            try:
                return self._neon_account_qr(name)
            except Exception as exc:
                detail = str(exc).strip() or type(exc).__name__
                self.logger.exception(
                    "event=account_qr_failed name=%s error=%s", name, detail
                )
                return {
                    "ok": False,
                    "session": name,
                    "status": "ERROR",
                    "error": f"{type(exc).__name__}: {detail}",
                }

        from whatsapp.api_client import WhatsAppAPIClient

        try:
            client = WhatsAppAPIClient.from_config(self.config)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        try:
            status = ""
            try:
                for item in client.list_sessions():
                    if str(item.get("name") or "") == name:
                        status = str(item.get("status") or "").upper()
                        break
            except Exception:
                status = ""

            if status in ("WORKING", "STARTED"):
                return {
                    "ok": False,
                    "session": name,
                    "status": status,
                    "error": "this account has no QR code — it is probably linked already.",
                }

            content = b""
            for attempt in range(4):
                try:
                    resp = client._request("GET", f"/api/{name}/auth/qr", retries=0)
                    content = resp.content or b""
                    if content:
                        break
                except Exception:
                    content = b""
                # No code (or a dead session) — restart it and wait for a
                # fresh one.  A restart is needed: a session whose pairing
                # code expired only comes back with one.
                client.restart_session(name)
                time.sleep(8)

            if not content:
                return {
                    "ok": False,
                    "session": name,
                    "error": "this account has no QR code — it is probably linked already.",
                }
            encoded = base64.b64encode(content).decode("ascii")
            return {
                "ok": True,
                "session": name,
                "data_url": "data:image/png;base64," + encoded,
            }
        except Exception as exc:
            return {
                "ok": False,
                "session": name,
                "error": "this account has no QR code — it is probably linked already.",
                "detail": str(exc),
            }
        finally:
            client.close()

    def get_qr_status(self, session: Any) -> Dict[str, Any]:
        """Live pairing status for the QR modal (neonize only).

        Polled once a second while the modal is open.  Returns the pairing
        state machine plus the current QR frame as a PNG ``data:`` URL, the
        seconds left on that frame, and the linked phone once pairing lands:
        ``{"ok": True, "session", "state", "qr_base64", "seconds_left",
        "phone", "push_name", "error", "status"}``.
        """
        name = str(session or "").strip()
        if not name:
            return {"ok": False, "error": "no account given"}
        if self._wa_provider() != "neonize":
            return {"ok": False, "session": name, "error": "neonize is not active"}
        try:
            from whatsapp.neonize_client import get_session

            sess = get_session(name, self.folders["state"], self.logger)
            status = sess.qr_status()
            return {
                "ok": True,
                "session": name,
                "state": status["state"],
                "qr_base64": status["qr_base64"],
                "seconds_left": int(status["seconds_left"] or 0),
                "phone": status.get("phone") or "",
                "push_name": status.get("push_name") or "",
                "error": status.get("error") or "",
                "status": status.get("status") or "",
            }
        except Exception as exc:  # pragma: no cover - defensive
            detail = str(exc).strip() or type(exc).__name__
            self.logger.exception(
                "event=qr_status_failed name=%s error=%s", name, detail
            )
            return {"ok": False, "session": name, "error": detail}

    def repair_whatsapp_sync(self, session: Any) -> Dict[str, Any]:
        """Re-sync WhatsApp's app state for one account (the contact names).

        WhatsApp keeps the saved contact names in its app state, and a run
        resolves an internal order id through that name.  When the local copy
        no longer verifies (``mismatching LTHash``) whatsmeow refuses every
        patch, so a chat the seller renamed on the phone keeps answering
        ``MISSING`` while the phone shows it perfectly.  The repair runs in the
        background: it may wait for the phone to answer a recovery snapshot,
        and the bridge call must not block the UI for that long.
        """
        name = str(session or "").strip()
        if not name:
            return {"ok": False, "error": "no account given"}
        if self._wa_provider() != "neonize":
            return {"ok": False, "session": name, "error": "neonize is not active"}
        try:
            sess, linked = self._neon_linked_session(name)
            if not linked:
                info = sess.store.get_account(name) or {}
                status = str(info.get("status") or sess.status or "DISCONNECTED")
                detail = str(getattr(sess, "last_error", "") or "").strip()
                return {
                    "ok": False,
                    "session": name,
                    "status": status,
                    "error": (
                        f"account {name!r} is not linked yet (status={status}) "
                        "— link it in Settings → Accounts"
                        + (f": {detail}" if detail else "")
                    ),
                }
            sess.repair_app_state_async()
            # Pull the live address book now as well, so a contact saved or
            # renamed seconds ago resolves without waiting for the background
            # app-state repair.  This is a bounded in-process read.
            refreshed = 0
            try:
                refreshed = int(sess.sync_contacts() or 0)
            except Exception as exc:  # pragma: no cover - defensive
                self.logger.debug(
                    "event=app_state_repair_contacts_failed name=%s error=%s",
                    name, exc,
                )
            self.logger.info(
                "event=app_state_repair name=%s source=ui contacts=%d",
                name, refreshed,
            )
            return {
                "ok": True, "session": name, "started": True,
                "contacts": refreshed,
            }
        except Exception as exc:  # pragma: no cover - defensive
            detail = str(exc).strip() or type(exc).__name__
            self.logger.exception(
                "event=app_state_repair_failed name=%s error=%s", name, detail
            )
            return {"ok": False, "session": name, "error": detail}

    def regenerate_qr(self, session: Any) -> Dict[str, Any]:
        """Reset the session so the next ``get_account_qr`` produces a fresh code."""
        name = str(session or "").strip()
        if not name:
            return {"ok": False, "error": "no account given"}
        try:
            from whatsapp.neonize_client import get_session

            sess = get_session(name, self.folders["state"], self.logger)
            sess.reset_qr()
            sess.stop(timeout=5.0)
            return {"ok": True, "session": name}
        except Exception as exc:  # pragma: no cover - defensive
            detail = str(exc).strip() or type(exc).__name__
            self.logger.exception(
                "event=qr_regenerate_failed name=%s error=%s", name, detail
            )
            return {"ok": False, "session": name, "error": detail}

    def save_whatsapp_accounts(self, accounts: Any) -> Dict[str, Any]:
        """Persist the account list and which ones are ticked."""
        if isinstance(accounts, str):
            try:
                accounts = json.loads(accounts)
            except (json.JSONDecodeError, TypeError):
                return {"ok": False, "error": "the account list is not valid JSON"}
        if not isinstance(accounts, list):
            return {"ok": False, "error": "the account list must be a list"}

        from whatsapp.neonize_store import account_name_key
        cleaned: List[Dict[str, Any]] = []
        seen: Dict[str, str] = {}
        for item in accounts:
            if isinstance(item, str):
                item = {"name": item}
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            key = account_name_key(name)
            if key in seen:
                if seen[key] == name:
                    continue  # exact repeat: keep the first row
                return {
                    "ok": False,
                    "error": (
                        f"account names must be unique: {seen[key]!r} and {name!r} "
                        "map to the same session file"
                    ),
                }
            seen[key] = name
            label = str(item.get("label") or name).strip() or name
            cleaned.append({
                "name": name,
                "label": label,
                "enabled": bool(item.get("enabled", False)),
            })
        if not cleaned:
            return {"ok": False, "error": "keep at least one WhatsApp account."}

        previous_config = copy.deepcopy(self.config)
        self.config.setdefault("whatsapp_api", {})
        self.config["whatsapp_api"]["accounts"] = cleaned
        # The first ticked account becomes the default session, so the
        # single-account code path keeps working.
        ticked = [a for a in cleaned if a["enabled"]]
        default_session = ticked[0]["name"] if ticked else cleaned[0]["name"]
        self.config["whatsapp_api"]["session_name"] = default_session
        if not self._persist_config(accounts=cleaned, session_name=default_session):
            self.config = previous_config
            return {
                "ok": False,
                "error": (
                    "could not save config.yaml; the account list was not "
                    "changed on disk."
                ),
            }
        self.logger.info(
            "event=accounts_saved count=%d enabled=%s",
            len(cleaned), ",".join(a["name"] for a in ticked) or "-",
        )
        return {"ok": True, "accounts": cleaned}

    def save_settings(self, base_url: str, api_key: str, session: str,
                      collect: Any = None, chat_workers: Any = None,
                      ocr_workers: Any = None,
                      skip_lens_on_empty_local: Any = None) -> Dict[str, Any]:
        """Persist the Settings view back into ``config.yaml`` (best effort).

        ``collect`` is the ``extraction.collect`` mode — ``"single"`` (one
        value per row: the order id, else the name, else the address) or
        ``"all"`` (the order id *and* the name *and* the address together).
        When it is not given the current mode is kept.

        ``chat_workers`` / ``ocr_workers`` are the parallelism knobs
        (``processing.*``).  ``None`` or blank keeps the current value; the
        accepted range is 1..8, so a typo cannot start a run with zero
        workers or an absurd pool.

        ``skip_lens_on_empty_local`` is the OCR switch
        (``ocr.skip_lens_on_empty_local``): when it is on, a clean empty
        Windows OCR read skips the Google Lens upload.  ``None`` or blank
        keeps the current value; only a recognisable boolean is written, so a
        typo cannot silently turn the skip off.

        ``api_key`` arrives from the page, which only ever *saw* the masked
        hint (:func:`_mask_api_key`).  A value that still carries the mask —
        or is simply unchanged — is not a new key, so the plaintext already in
        ``config.yaml`` is kept; only a genuinely typed, unmasked string
        replaces it.
        """
        api_cfg = (self.config.get("whatsapp_api", {}) or {})
        current_key = str(api_cfg.get("api_key") or "")
        incoming_key = str(api_key or "")
        previous_config = copy.deepcopy(self.config)

        if _looks_masked(incoming_key) or incoming_key == _mask_api_key(current_key):
            stored_key = current_key
        elif incoming_key == "" and current_key:
            # An empty box after a masked hint means "leave it alone"; clearing
            # a configured key requires typing a value, so a blank submit
            # cannot silently disconnect the app.
            stored_key = current_key
        else:
            stored_key = incoming_key

        values = {
            "base_url": str(base_url or "").strip(),
            "api_key": stored_key,
            "session_name": str(session or "").strip() or "default",
        }
        if not values["base_url"]:
            if self._wa_provider() == "neonize":
                # neonize runs in-process; an old config may not carry a URL
                # and the Processing Save must not be blocked by that.
                values["base_url"] = str(api_cfg.get("base_url") or "")
            else:
                return {"ok": False, "error": "API URL must not be empty."}

        collect_mode = None
        if collect is not None:
            mode = str(collect or "single").strip().lower()
            if mode not in ("single", "all"):
                return {"ok": False, "error": "collect must be 'single' or 'all'."}
            collect_mode = mode

        speed: Dict[str, int] = {}
        for name, raw in (
            ("chat_workers", chat_workers),
            ("ocr_workers", ocr_workers),
        ):
            if raw is None or str(raw).strip() == "":
                continue
            try:
                parsed = int(str(raw).strip())
            except (TypeError, ValueError):
                return {"ok": False, "error": f"{name} must be a whole number."}
            if parsed < 1 or parsed > 8:
                return {"ok": False, "error": f"{name} must be between 1 and 8."}
            speed[name] = parsed

        ocr_values: Dict[str, bool] = {}
        blank_ocr = (
            skip_lens_on_empty_local is None
            or str(skip_lens_on_empty_local).strip() == ""
        )
        if not blank_ocr:
            ocr_values["skip_lens_on_empty_local"] = _bool_setting(
                skip_lens_on_empty_local, True
            )

        # Validate everything before touching the live config, so a rejected
        # form never leaves a half-applied settings section behind.
        self.config.setdefault("whatsapp_api", {})
        self.config["whatsapp_api"].update(values)
        if collect_mode:
            self.config.setdefault("extraction", {})["collect"] = collect_mode
        if speed:
            self.config.setdefault("processing", {}).update(speed)
        if ocr_values:
            if not isinstance(self.config.get("ocr"), dict):
                self.config["ocr"] = {}
            self.config["ocr"].update(ocr_values)

        if not self._persist_config(
            base_url=values["base_url"],
            api_key=values["api_key"],
            session_name=values["session_name"],
            **(({"collect": collect_mode} if collect_mode else {})),
            **(({"processing": speed} if speed else {})),
            **(({"ocr": ocr_values} if ocr_values else {})),
        ):
            self.config = previous_config
            return {
                "ok": False,
                "error": (
                    "could not save config.yaml; the existing file was left "
                    "untouched and the settings were not changed."
                ),
            }
        saved_ocr = self.config.get("ocr")
        if not isinstance(saved_ocr, dict):
            saved_ocr = {}
        self.logger.info(
            "Settings saved: %s session=%s collect=%s chat_workers=%s "
            "ocr_workers=%s skip_lens_on_empty_local=%s",
            values["base_url"], values["session_name"],
            (self.config.get("extraction", {}) or {}).get("collect"),
            (self.config.get("processing", {}) or {}).get("chat_workers"),
            (self.config.get("processing", {}) or {}).get("ocr_workers"),
            saved_ocr.get("skip_lens_on_empty_local"),
        )
        return {"ok": True}

    def start_extraction(self, start_id: Any, end_id: Any, dry_run: Any,
                         reprocess: Any = False) -> Dict[str, Any]:
        """RUN button. Validates the range and starts the worker thread."""
        # Atomic from the check to ``_running.set()``: two concurrent bridge
        # calls must never both pass the guard and race for ``_control``.
        if not self._run_start_lock.acquire(blocking=False):
            return {"ok": False, "error": "A run is already in progress."}
        try:
            return self._start_extraction_locked(
                start_id, end_id, dry_run, reprocess
            )
        finally:
            self._run_start_lock.release()

    def _start_extraction_locked(self, start_id: Any, end_id: Any,
                                 dry_run: Any, reprocess: Any) -> Dict[str, Any]:
        if self._running.is_set():
            return {"ok": False, "error": "A run is already in progress."}

        blocked = self._licence_gate()
        if blocked:
            self.logger.warning("licence: run refused - %s", blocked)
            return {"ok": False, "error": blocked}

        try:
            start, end = int(str(start_id).strip()), int(str(end_id).strip())
        except (TypeError, ValueError):
            self._emit_log("ERROR: Start ID and End ID must be whole numbers.")
            return {"ok": False, "error": "Start/End ID must be whole numbers."}

        if end < start:
            start, end = end, start
        if (end - start) > 5000:
            self._emit_log(f"WARN: {end - start + 1} chats — that can take a long time.")

        dry_run = bool(dry_run)
        reprocess = bool(reprocess)
        out_cfg = (self.config.get("output", {}) or {})
        output = out_cfg.get("default_file") or "orders.csv"
        if not os.path.isabs(output):
            output = os.path.join(self.data_dir, output)
        output_format = "csv" if output.lower().endswith(".csv") else "notepad"

        # Fresh control so a previous stop never bleeds into this run.
        self._control = RunControl()
        self._counts = {"total": 0, "success": 0, "failed": 0}
        # The review flags belong to the run that produced them.  A fresh run
        # (especially a Reprocess that fixes a row) must not inherit the
        # "Needs review" marks of the previous one.
        self._review_flags.clear()
        self._running.set()
        self._paused.clear()
        self._emit_running()
        self._emit_stats(0, 0, 0)

        self._worker = threading.Thread(
            target=self._worker_main,
            args=(start, end, output, output_format, dry_run, reprocess),
            name="OrderCartWorker",
            daemon=True,
        )
        self._worker.start()
        self.logger.info(
            "Run started %s-%s (dry_run=%s, reprocess=%s)",
            start, end, dry_run, reprocess,
        )
        return {"ok": True}

    def pause(self) -> Dict[str, Any]:
        """Pause / resume toggle."""
        if not self._running.is_set():
            return {"ok": False}
        paused = self._control.toggle_pause()
        if paused:
            self._paused.set()
            self._emit_log("— Paused — press Resume to continue —")
        else:
            self._paused.clear()
            self._emit_log("— Resumed —")
        self._emit_running()
        return {"ok": True, "paused": paused}

    def stop(self) -> Dict[str, Any]:
        """Stop the run after the current chat finishes."""
        if not self._running.is_set():
            return {"ok": False}
        self._control.request_stop()
        self._emit_log("— Stop requested — finishing the current chat —")
        return {"ok": True}

    # ------------------------------------------------------------------
    # Auto reply — the auto_reply/ package is imported only when used, so a
    # normal start stays lazy (no cv2 / requests on the import path).
    # ------------------------------------------------------------------
    def _reset_auto_reply_state(self) -> None:
        """Every launch begins with auto reply stopped and the flag honest."""
        with self._auto_reply_lock:
            leftover = list(self._auto_reply_services.values())
            self._auto_reply_services.clear()
        for service in leftover:  # pragma: no cover - a fresh Api has none
            try:
                service.stop()
            except Exception:
                pass
        self._set_auto_reply_enabled(False, reason="start-up")

    def _write_auto_reply_enabled(self, enabled: bool) -> bool:
        """Persist the master switch, keeping the in-memory value as given."""
        try:
            saved = bool(self._persist_config(auto_reply={"enabled": bool(enabled)}))
        except Exception as exc:
            saved = False
            self.logger.warning("could not save the auto reply state: %s", exc)
        if not saved:
            self.logger.warning(
                "event=auto_reply_state_unsaved enabled=%s - config.yaml kept "
                "the old value", bool(enabled),
            )
        return saved

    def _set_auto_reply_enabled(self, enabled: bool, reason: str = "") -> bool:
        """Make ``auto_reply.enabled`` equal the running services.

        The flag is both the master switch and the gate inside
        :class:`auto_reply.service.AutoReplyService`, so it must never describe
        a wish from a previous session.  Returns True when it needed no change
        or the change reached ``config.yaml``.
        """
        section = self.config.get("auto_reply")
        if not isinstance(section, dict):
            section = {}
            self.config["auto_reply"] = section
        if bool(section.get("enabled")) == bool(enabled):
            return True
        section["enabled"] = bool(enabled)
        saved = self._write_auto_reply_enabled(enabled)
        self.logger.info(
            "event=auto_reply_state enabled=%s reason=%s",
            bool(enabled), reason or "-",
        )
        return saved

    # ------------------------------------------------------------------
    # WhatsApp chats panel (Dashboard card): list, open, send
    # ------------------------------------------------------------------
    def get_whatsapp_chats(self, search: Any = "", limit: Any = 40) -> Dict[str, Any]:
        """Recent chats of the configured accounts, for the Dashboard card.

        Reads the local neonize store only (no WhatsApp traffic): the chat
        list is what the app already synced, newest message first.  With no
        search text it returns the newest ``limit`` chats; with one it matches
        the chat name / display name / JID.
        """
        if self._wa_provider() != "neonize":
            return {
                "ok": False,
                "error": "the chats panel needs the built-in WhatsApp (neonize).",
            }
        from whatsapp.neonize_client import get_session

        needle = str(search or "").strip().lower()
        try:
            cap = max(1, min(int(limit or 40), 200))
        except (TypeError, ValueError):
            cap = 40
        chats: List[Dict[str, Any]] = []
        seen = set()
        for account in self._configured_accounts():
            name = str(account.get("name") or "")
            if not name:
                continue
            try:
                # Same bounded, reconnect-aware session access as every other
                # account caller; never creates a QR wait on this panel.
                session, _linked = self._neon_linked_session(name)
                rows = session.store.list_chats(name)
            except Exception as exc:
                self.logger.debug(
                    "chats panel: %s unreadable: %s", name, exc
                )
                continue
            for row in rows:
                jid = str(row.get("jid") or "")
                key = (name, jid)
                if not jid or key in seen:
                    continue
                title = str(
                    row.get("display_name") or row.get("name")
                    or row.get("contact_name") or ""
                ).strip()
                # A bare "@lid" title is never a name; _contact_title_for
                # resolves the real one below (or the readable number).
                if title.endswith("@lid"):
                    title = ""
                # A row with no name yet still matches its JID; the final
                # title pass below fills it with the contact name or number.
                if needle and needle not in title.lower() and needle not in jid.lower():
                    continue
                seen.add(key)
                chats.append({
                    "account": name,
                    "label": account.get("label") or name,
                    "jid": jid,
                    "title": title,
                    "group": bool(int(row.get("is_group") or 0)),
                    "last_ts": int(row.get("last_message_ts") or 0),
                })
        chats.sort(key=lambda c: c["last_ts"], reverse=True)
        capped = chats[:cap]
        # A chat stored under its ``@lid`` shows the bare LID number as its
        # title; resolve the saved contact name through the phone-number
        # alias first, and a readable phone number last.
        for chat in capped:
            account_name = str(chat.get("account") or "")
            jid = str(chat.get("jid") or "")
            name = self._contact_title_for(account_name, jid)
            if name:
                chat["title"] = name
            elif not needle:
                phone = self._phone_from_jid(jid)
                if phone:
                    chat["title"] = phone
            if not chat.get("title"):
                chat["title"] = jid
        return {"ok": True, "chats": capped}

    @staticmethod
    def _phone_from_jid(jid: str) -> str:
        """A readable ``+91…`` number from a JID, or "" (LIDs / groups)."""
        text = str(jid or "").strip()
        if not text or text.endswith("@g.us") or text.endswith("@lid"):
            return ""
        user = text.split("@", 1)[0]
        return "+" + user if user.isdigit() else ""

    def _contact_title_for(self, account_name: str, jid: str) -> str:
        """The best saved name for one chat JID.

        WhatsApp often stores a 1:1 chat under its opaque ``@lid`` while the
        address book names the ``@s.whatsapp.net`` alias (or the reverse).
        The LID map is checked so the saved name is found either way, and a
        LID with no saved name never wins over the raw number: "" means "no
        name" and the caller falls back.
        """
        if not account_name or not jid:
            return ""
        try:
            session, _linked = self._neon_linked_session(account_name)
            store = getattr(session, "store", None)
            if store is None:
                return ""
            candidates = [jid]
            for alias in ("_alias_jids",):
                finder = getattr(store, alias, None)
                if callable(finder):
                    try:
                        candidates.extend(finder(account_name, jid) or [])
                    except Exception:
                        pass
                    break
            best = ""
            for candidate in candidates:
                row = store.get_contact(account_name, candidate) or {}
                for key in ("name", "full_name", "first_name", "push_name"):
                    value = str(row.get(key) or "").strip()
                    if value and not value.endswith("@lid"):
                        best = value
                        break
                if best:
                    break
            return best
        except Exception:
            return ""

    def get_whatsapp_chat_messages(self, account: Any, jid: Any,
                                   limit: Any = 30, before: Any = None,
                                   with_media: Any = False,
                                   title: Any = "") -> Dict[str, Any]:
        """Recent messages of one chat (newest first), WAHA-shaped dicts.

        ``before`` is the oldest timestamp already on screen: the panel asks
        for it when the seller scrolls up, so the store keeps answering one
        window at a time (``timestamp < before``).  ``with_media`` embeds the
        newest few pictures as ``data:`` URIs, capped in count and bytes so a
        chat full of photos can never send gigabytes through the bridge.
        """
        if self._wa_provider() != "neonize":
            return {
                "ok": False,
                "error": "the chats panel needs the built-in WhatsApp (neonize).",
            }
        account_name = str(account or "").strip()
        chat_jid = str(jid or "").strip()
        if not account_name or not chat_jid:
            return {"ok": False, "error": "no chat given."}
        try:
            cap = max(1, min(int(limit or 30), 200))
        except (TypeError, ValueError):
            cap = 30
        try:
            before_ts = max(0, int(before or 0))
        except (TypeError, ValueError):
            before_ts = 0
        try:
            session, _linked = self._neon_linked_session(account_name)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        store = getattr(session, "store", None)
        get_messages = getattr(store, "get_messages", None)
        if not callable(get_messages):
            return {"ok": False, "error": "this account has no message store."}
        # The header shows the resolved contact name when the page does not
        # carry one yet (the list resolves it, the chat view asks again).
        resolved = str(title or "").strip()
        if not resolved or resolved.endswith("@lid"):
            resolved = self._contact_title_for(account_name, chat_jid)
        if not resolved:
            resolved = self._phone_from_jid(chat_jid) or chat_jid
        try:
            # Read a wider window than the page when filtering by timestamp,
            # then cut it to ``cap``: the store answers newest-first only.
            rows = get_messages(account_name, chat_jid, limit=cap * 3)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if before_ts:
            rows = [
                row for row in rows
                if int(row.get("timestamp") or 0) < before_ts
            ]
        has_more = len(rows) > cap
        rows = rows[:cap]
        if with_media:
            rows = self._attach_chat_media(session, account_name,
                                           chat_jid, rows)
        return {"ok": True, "messages": rows, "has_more": has_more,
                "title": resolved}

    #: The chat panel embeds at most this many pictures, each up to this many
    #: bytes: enough for a readable thumbnail wall, bounded through the bridge.
    _CHAT_MEDIA_LIMIT = 6
    _CHAT_MEDIA_MAX_BYTES = 400 * 1024

    def _attach_chat_media(self, session: Any, account_name: str,
                           chat_jid: str, rows: List[Dict[str, Any]]
                           ) -> List[Dict[str, Any]]:
        """Embed the newest images of a message page as ``data:`` URIs.

        A download failure never fails the page: the row keeps its placeholder
        marker and the panel shows "photo not available" instead of breaking
        the whole chat window.
        """
        attached = 0
        for row in rows:
            if attached >= self._CHAT_MEDIA_LIMIT:
                break
            if str(row.get("type") or "") != "image":
                continue
            message_id = str(row.get("id") or "")
            if not message_id:
                continue
            try:
                proto = session.store.get_proto(
                    account_name, chat_jid, message_id
                )
                if not proto:
                    continue
                data = session.download(proto)
            except Exception:
                row["media_error"] = True
                continue
            if not data or len(data) > self._CHAT_MEDIA_MAX_BYTES:
                continue
            mime = str(
                row.get("mimetype")
                or (row.get("media") or {}).get("mimetype")
                or "image/jpeg"
            )
            row["media_data"] = "data:%s;base64,%s" % (
                mime, base64.b64encode(data).decode("ascii")
            )
            attached += 1
        return rows

    def send_whatsapp_message(self, account: Any, jid: Any,
                              text: Any) -> Dict[str, Any]:
        """Send one text message from the Dashboard card.

        The message goes out on the seller's linked phone through the same
        neonize client the auto-reply uses; the live MessageEv stores it like
        any other message, so it appears in the chat history on the next read.
        """
        if self._wa_provider() != "neonize":
            return {
                "ok": False,
                "error": "the chats panel needs the built-in WhatsApp (neonize).",
            }
        from whatsapp.neonize_client import get_session

        account_name = str(account or "").strip()
        chat_jid = str(jid or "").strip()
        body = str(text or "").strip()
        if not account_name or not chat_jid:
            return {"ok": False, "error": "no chat given."}
        if not body:
            return {"ok": False, "error": "the message is empty."}
        if len(body) > 4000:
            return {"ok": False, "error": "the message is too long (4000 characters)."}
        try:
            session, _linked = self._neon_linked_session(account_name)
            if session.client is None:
                return {
                    "ok": False,
                    "error": "this account is not connected yet — link it in Settings first.",
                }
            session.client.send_message(chat_jid, body)
        except Exception as exc:
            self.logger.warning(
                "event=chat_send_failed account=%s error=%s", account_name, exc
            )
            return {"ok": False, "error": str(exc)}
        self.logger.info(
            "event=chat_message_sent account=%s jid=%s", account_name, chat_jid
        )
        return {"ok": True}

    def get_auto_reply_settings(self) -> Dict[str, Any]:
        from auto_reply.settings import AutoReplySettings

        return {
            "ok": True,
            "settings": AutoReplySettings.from_config(self.config).to_dict(),
        }

    def save_auto_reply_settings(self, payload: Any = None) -> Dict[str, Any]:
        from auto_reply.settings import AutoReplySettings

        current = AutoReplySettings.from_config(self.config).to_dict()
        raw = payload if isinstance(payload, dict) else {}
        for key in list(current):
            if key in raw:
                current[key] = raw[key]
        settings = AutoReplySettings(**current)
        settings.validate()
        values = settings.to_dict()
        previous_config = copy.deepcopy(self.config)
        self.config.setdefault("auto_reply", {}).update(values)
        try:
            saved = self._persist_config(auto_reply=values)
        except Exception as exc:
            self.config = previous_config
            return {"ok": False, "error": str(exc)}
        if not saved:
            self.config = previous_config
            return {
                "ok": False,
                "error": "could not save config.yaml; the auto-reply settings were not changed.",
            }
        self.logger.info(
            "event=auto_reply_settings_saved enabled=%s", settings.enabled
        )
        # A running service holds its own settings snapshot, so a Save while it
        # is listening must reach it — otherwise the templates on screen and
        # the templates on the wire disagree until the next Stop/Start.
        with self._auto_reply_lock:
            services = list(self._auto_reply_services.values())
        if not settings.enabled:
            if services:
                self.stop_auto_reply()
        else:
            for service in services:
                try:
                    service.update_settings(settings)
                except Exception as exc:  # pragma: no cover - defensive
                    self.logger.warning(
                        "event=auto_reply_settings_apply_failed error=%s", exc
                    )
        return {"ok": True, "settings": values}

    def set_auto_reply_account(self, account: Any, enabled: Any = True) -> Dict[str, Any]:
        """Mark one WhatsApp account as allowed (or not) to auto-reply."""
        from auto_reply.settings import AutoReplySettings

        name = str(account or "").strip()
        if not name:
            return {"ok": False, "error": "no account given"}
        settings = AutoReplySettings.from_config(self.config)
        names = [
            str(item).strip() for item in (settings.accounts or [])
            if str(item).strip()
        ]
        want = bool(enabled)
        if want and name not in names:
            names.append(name)
        if not want and name in names:
            names.remove(name)
        settings.accounts = names
        previous_config = copy.deepcopy(self.config)
        section = self.config.setdefault("auto_reply", {})
        section["accounts"] = names
        # The mark says which accounts may reply; whether anything is actually
        # listening is owned by start/stop below (and by the start-up reset),
        # so this write never flips the master switch on its own.
        try:
            saved = self._persist_config(auto_reply={"accounts": names})
        except Exception as exc:
            self.config = previous_config
            return {"ok": False, "error": str(exc)}
        if not saved:
            self.config = previous_config
            return {
                "ok": False,
                "error": "could not save config.yaml; the account mark was not changed.",
            }

        with self._auto_reply_lock:
            already = name in self._auto_reply_services
        warning = ""
        if want and not already:
            result = self.start_auto_reply(name)
            if not result.get("ok"):
                warning = str(result.get("error") or "")
                self.logger.warning(
                    "event=auto_reply_start_deferred error=%s", warning
                )
        elif not want and already:
            self.stop_auto_reply(name)
        with self._auto_reply_lock:
            running = bool(self._auto_reply_services)
        self._set_auto_reply_enabled(running, reason="account-mark")
        self.logger.info(
            "event=auto_reply_account account=%s enabled=%s", name, want
        )
        return {"ok": True, "accounts": names, "warning": warning}

    def get_auto_reply_status(self) -> Dict[str, Any]:
        with self._auto_reply_lock:
            services = dict(self._auto_reply_services)
        return {
            "ok": True,
            "running": bool(services),
            "accounts": sorted(services),
            "replies_sent": sum(
                int(getattr(service, "replies_sent", 0) or 0)
                for service in services.values()
            ),
            "pending": sum(
                int(getattr(service, "pending", 0) or 0)
                for service in services.values()
            ),
            "errors": {
                name: str(getattr(service, "last_error", "") or "")
                for name, service in services.items()
                if getattr(service, "last_error", "")
            },
        }

    def start_auto_reply(self, account: Any = None) -> Dict[str, Any]:
        """Attach the listeners to every ticked account (idempotent)."""
        from auto_reply.service import AutoReplyService
        from auto_reply.settings import AutoReplySettings

        ticked = [
            str(item.get("name") or "").strip()
            for item in self._enabled_accounts()
        ]
        ticked = [name for name in ticked if name]
        configured = {
            str(item.get("name") or "").strip()
            for item in self._configured_accounts()
        }
        wanted = str(account or "").strip() if account is not None else ""
        if wanted and wanted not in configured:
            return {
                "ok": False,
                "error": "%s is not a configured WhatsApp account" % wanted,
                "accounts": [],
                "skipped": [],
            }
        names = [wanted] if wanted else ticked
        if not names:
            return {
                "ok": False,
                "error": "no WhatsApp account is ticked in Settings",
                "accounts": [],
                "skipped": [],
            }

        # Start is the explicit switch, so the master flag goes on *before* the
        # service is built: AutoReplyService drops every message while the flag
        # is off, and a service that cannot reply is worse than none.  If no
        # account can start, the flag is turned back off below.
        self._set_auto_reply_enabled(True, reason="start")
        settings = AutoReplySettings.from_config(self.config)

        started: List[str] = []
        skipped: List[str] = []
        failures: List[str] = []
        with self._auto_reply_lock:
            for name in names:
                if name in self._auto_reply_services:
                    started.append(name)
                    continue
                try:
                    session, linked = self._neon_linked_session(name)
                    if not linked:
                        skipped.append(name)
                        self.logger.warning(
                            "event=auto_reply_account_offline account=%s - "
                            "not linked after reconnect attempt, auto reply cannot run",
                            name,
                        )
                        continue
                    service = AutoReplyService(
                        name, session, config=self.config, settings=settings,
                        logger=self.logger,
                    )
                    service.start()
                    self._auto_reply_services[name] = service
                    started.append(name)
                except Exception as exc:
                    skipped.append(name)
                    failures.append("%s: %s" % (name, exc))
                    self.logger.warning(
                        "event=auto_reply_start_failed account=%s error=%s", name, exc
                    )

        if started:
            marks = [
                str(item).strip()
                for item in (getattr(settings, "accounts", None) or [])
                if str(item).strip()
            ]
            added = [name for name in started if name not in marks]
            if added:
                marks.extend(added)
                settings.accounts = marks
                section = self.config.setdefault("auto_reply", {})
                section["accounts"] = marks
                try:
                    self._persist_config(auto_reply={"accounts": marks})
                except Exception as exc:
                    self.logger.warning(
                        "event=auto_reply_marks_save_failed error=%s", exc
                    )

        self.logger.info(
            "event=auto_reply_start accounts=%s skipped=%s",
            ",".join(started), ",".join(skipped),
        )
        # Keep the switch truthful: nothing listening means OFF, even when the
        # caller asked for a start.
        self._set_auto_reply_enabled(bool(started), reason="start-result")
        status = self.get_auto_reply_status()
        status["skipped"] = skipped
        if not started:
            if skipped:
                reason = "not linked or not listening: " + ", ".join(skipped)
            elif failures:
                reason = failures[0]
            else:
                reason = "no WhatsApp account could start"
            return {
                "ok": False,
                "error": reason,
                "accounts": [],
                "skipped": skipped,
                "status": status,
            }
        return {
            "ok": True,
            "accounts": started,
            "skipped": skipped,
            "status": status,
        }

    def stop_auto_reply(self, account: Any = None) -> Dict[str, Any]:
        name = str(account or "").strip() if account is not None else ""
        with self._auto_reply_lock:
            if name:
                service = self._auto_reply_services.pop(name, None)
                services = [service] if service is not None else []
            else:
                services = list(self._auto_reply_services.values())
                self._auto_reply_services.clear()
        for service in services:
            try:
                service.stop()
            except Exception as exc:  # pragma: no cover - defensive
                self.logger.warning("event=auto_reply_stop_failed error=%s", exc)
        with self._auto_reply_lock:
            still_running = bool(self._auto_reply_services)
        # Stop is immediate and final for the flag: only an explicit Start (or
        # the per-account mark) may turn it back on.
        self._set_auto_reply_enabled(still_running, reason="stop")
        self.logger.info("event=auto_reply_stopped")
        return {"ok": True, "status": self.get_auto_reply_status()}

    def open_logs_folder(self) -> Dict[str, Any]:
        path = self.folders["logs"]
        try:
            if os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as exc:  # pragma: no cover - platform dependent
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def get_failed_info(self) -> Dict[str, Any]:
        """How many pictures the last run put into ``failed/``, and where."""
        folder = self.folders.get("failed") or os.path.join(self.data_dir, "failed")
        return {"count": int(self._failed_count or 0), "folder": folder}

    def open_failed_folder(self) -> Dict[str, Any]:
        """Open the ``failed/`` folder in Explorer."""
        folder = self.folders.get("failed") or os.path.join(self.data_dir, "failed")
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)  # type: ignore[attr-defined]
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "folder": folder, "count": int(self._failed_count or 0)}

    # ------------------------------------------------------------------
    # Frameless window controls (the page's own title-bar strip)
    # ------------------------------------------------------------------
    def _live_window(self) -> Optional[webview.Window]:
        """The pywebview window, or ``None`` once it is being torn down."""
        if self._window is not None:
            return self._window
        try:
            return webview.windows[0] if webview.windows else None
        except Exception:  # pragma: no cover - GUI stack already gone
            return None

    def _window_hwnd(self) -> Optional[int]:
        """Resolve the *live* HWND on every call.

        The native form is created during the ``webview.start`` call, so a handle
        captured in ``bind_window()`` can still be ``None`` (or stale after a
        re-create).  Asking the window each time keeps minimise, maximise and
        the resize loop honest.
        """
        window = self._live_window()
        if window is None:
            return None
        try:
            handle = int(window.native.Handle.ToInt64())
        except Exception:  # pragma: no cover - non-WinForms backend
            return None
        return handle or None

    # -- Win32 primitives (physical pixels: no DPI jitter) ----------------
    @staticmethod
    def _win32() -> Any:
        import ctypes
        from ctypes import wintypes

        return ctypes, wintypes

    def _physical_window_rect(
        self, hwnd: int
    ) -> Optional[Tuple[int, int, int, int]]:
        """The window rect in physical pixels: ``(x, y, width, height)``."""
        try:
            ctypes, wintypes = self._win32()
            rect = wintypes.RECT()
            if not ctypes.windll.user32.GetWindowRect(
                wintypes.HWND(hwnd), ctypes.byref(rect)
            ):
                return None
            return (
                int(rect.left),
                int(rect.top),
                int(rect.right - rect.left),
                int(rect.bottom - rect.top),
            )
        except Exception:  # pragma: no cover - defensive
            return None

    def _physical_cursor_pos(self) -> Optional[Tuple[int, int]]:
        """The cursor in physical screen pixels (matches ``GetWindowRect``)."""
        try:
            ctypes, wintypes = self._win32()
            point = wintypes.POINT()
            if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
                return None
            return (int(point.x), int(point.y))
        except Exception:  # pragma: no cover - defensive
            return None

    def _monitor_work_area(
        self, hwnd: int
    ) -> Optional[Tuple[int, int, int, int]]:
        """The work area (taskbar excluded) of the monitor holding *hwnd*."""
        try:
            ctypes, wintypes = self._win32()

            class MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD),
                ]

            user32 = ctypes.windll.user32
            # HMONITOR is pointer-sized: without an explicit restype ctypes
            # truncates it to 32 bits and GetMonitorInfoW then fails.
            user32.MonitorFromWindow.restype = ctypes.c_void_p
            monitor = user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # NEAREST
            if not monitor:
                return None
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if not user32.GetMonitorInfoW(
                ctypes.c_void_p(monitor), ctypes.byref(info)
            ):
                return None
            work = info.rcWork
            return (int(work.left), int(work.top), int(work.right), int(work.bottom))
        except Exception:  # pragma: no cover - defensive
            return None

    def _dpi_scale(self, hwnd: int) -> float:
        """The window's DPI scale (1.0 at 96 dpi, 1.25 at 125 %, ...)."""
        try:
            ctypes, wintypes = self._win32()
            dpi = int(ctypes.windll.user32.GetDpiForWindow(wintypes.HWND(hwnd)) or 96)
        except Exception:  # pragma: no cover - older Windows
            dpi = 96
        return max(1.0, dpi / 96.0)

    def _window_min_size(self, hwnd: int) -> Tuple[int, int]:
        """The minimum window size in physical pixels (DPI-aware)."""
        scale = self._dpi_scale(hwnd)
        return (
            max(1, int(round(WINDOW_MIN_WIDTH * scale))),
            max(1, int(round(WINDOW_MIN_HEIGHT * scale))),
        )

    def _set_window_rect(
        self, hwnd: int, rect: Tuple[int, int, int, int]
    ) -> bool:
        """Move/resize without stealing focus or changing the z-order."""
        try:
            ctypes, wintypes = self._win32()
            x, y, width, height = (int(v) for v in rect)
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            return bool(
                ctypes.windll.user32.SetWindowPos(
                    wintypes.HWND(hwnd),
                    None,
                    x,
                    y,
                    width,
                    height,
                    SWP_NOZORDER | SWP_NOACTIVATE,
                )
            )
        except Exception:  # pragma: no cover - defensive
            return False

    def _is_window(self, hwnd: int) -> bool:
        try:
            ctypes, wintypes = self._win32()
            return bool(ctypes.windll.user32.IsWindow(wintypes.HWND(hwnd)))
        except Exception:  # pragma: no cover - defensive
            return False

    def _set_native_rounding(self, hwnd: int, rounded: bool) -> None:
        """Match DWM's native corners to the page frame.

        ``_style_native_window`` rounds the frame; a maximized window must be
        square, otherwise the desktop peeks through the rounded top corners.
        Unsupported DWM attributes are ignored.
        """
        try:
            ctypes, wintypes = self._win32()
            preference = ctypes.c_int(2 if rounded else 1)  # ROUND / DONOTROUND
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                33,  # DWMWA_WINDOW_CORNER_PREFERENCE
                ctypes.byref(preference),
                ctypes.sizeof(preference),
            )
        except Exception:  # pragma: no cover - older Windows
            pass

    def _window_is_maximized(self) -> bool:
        """Is the window filling its monitor's work area?

        Geometry is the source of truth, so a native restore (Win+Down, a snap
        to the side) cannot leave the ``❐`` glyph stuck.  While a resize drag is
        running the flag is trusted instead: the pointer may legitimately fill
        the work area for one frame.
        """
        if self._resize is not None:
            return bool(self._maximized)
        hwnd = self._window_hwnd()
        if hwnd is None:
            return bool(self._maximized)
        rect = self._physical_window_rect(hwnd)
        work = self._monitor_work_area(hwnd)
        if rect is None or work is None:
            return bool(self._maximized)
        target = _maximize_rect(work)
        matches = all(abs(a - b) <= 2 for a, b in zip(rect, target))
        if not matches and self._maximized:
            # The user restored or snapped the window natively; the saved
            # normal rect no longer describes anything real.
            self._maximized = False
            self._restore_rect = None
            self._set_native_rounding(hwnd, True)
        return matches

    def _native_state(self) -> str:
        """The WinForms ``WindowState`` as text (``Normal`` / ``Maximized`` / …).

        Only used to get the *native* form out of a state our own
        ``SetWindowPos`` maximize does not use, so it is read on demand.
        """
        window = self._live_window()
        if window is None:
            return ""
        try:
            return str(window.native.WindowState)
        except Exception:  # pragma: no cover - non-WinForms backend
            return ""

    def _normalize_native_state(self) -> None:
        """Return a minimised / natively maximised form to ``Normal``.

        Our maximize positions the window on ``rcWork`` with ``SetWindowPos``
        and leaves ``WindowState`` alone.  A native Win+Up does the opposite,
        and Windows ignores ``SetWindowPos`` while the form reports
        ``Maximized`` — so normalise first, then place the window.
        """
        state = self._native_state()
        if "Minimized" not in state and "Maximized" not in state:
            return
        window = self._live_window()
        if window is None:
            return
        try:
            window.restore()  # marshalled to the WinForms UI thread
        except Exception:  # pragma: no cover - defensive
            pass

    def window_minimize(self) -> Dict[str, Any]:
        """Minimise the window (the title-bar ``-`` button)."""
        self._resize = None
        window = self._live_window()
        if window is None:
            return {"ok": False, "error": "no window"}
        try:
            # pywebview marshals this onto the WinForms UI thread itself.
            window.minimize()
            return {"ok": True}
        except Exception as exc:
            hwnd = self._window_hwnd()
            if hwnd is None:
                return {"ok": False, "error": str(exc)}
            try:
                ctypes, wintypes = self._win32()
                # SW_MINIMIZE: a queued request, safe from the bridge thread.
                ctypes.windll.user32.ShowWindow(wintypes.HWND(hwnd), 6)
                return {"ok": True}
            except Exception as inner:  # pragma: no cover - defensive
                return {"ok": False, "error": str(inner)}

    def window_toggle_maximize(self) -> Dict[str, Any]:
        """Maximise to the monitor work area / restore the saved normal rect.

        A frameless WinForms window maximised through ``WindowState`` covers
        the taskbar.  Positioning it on ``rcWork`` instead behaves like a
        titled window, and the exact normal rect is restored afterwards.  A
        native Win+Up leaves the form in ``Maximized`` (where ``SetWindowPos``
        is ignored), so it is normalised first and then placed on ``rcWork``;
        when no normal rect was ever saved (a snapped window), the restore uses
        a centred 86 % of the work area instead of doing nothing.
        """
        if os.name != "nt":
            return {"ok": False, "error": "unsupported platform"}
        # A click on the strip ends any drag; a stale anchor must not move the
        # maximized window on the next frame.
        self._resize = None
        self._normalize_native_state()
        hwnd = self._window_hwnd()
        if hwnd is None:
            return {"ok": False, "error": "no window"}
        try:
            work = self._monitor_work_area(hwnd)
            min_width, min_height = self._window_min_size(hwnd)
            if self._window_is_maximized():
                restore = self._restore_rect
                if restore is None:
                    restore = _default_restore_rect(work, min_width, min_height)
                rect = _clamp_window_rect(restore, min_width, min_height, work)
                if not self._set_window_rect(hwnd, rect):
                    return {"ok": False, "error": "could not restore"}
                self._restore_rect = None
                self._maximized = False
                self._set_native_rounding(hwnd, True)
            else:
                current = self._physical_window_rect(hwnd)
                if current is None or work is None:
                    window = self._live_window()
                    if window is None:
                        return {"ok": False, "error": "no window"}
                    window.maximize()
                    self._maximized = True
                else:
                    if not self._set_window_rect(hwnd, _maximize_rect(work)):
                        return {"ok": False, "error": "could not maximize"}
                    self._restore_rect = current
                    self._maximized = True
                    self._set_native_rounding(hwnd, False)
        except Exception as exc:  # pragma: no cover - defensive
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "maximized": self._maximized}

    def window_state(self) -> Dict[str, Any]:
        """Is the window maximised?  Keeps the □ / ❐ glyph honest after a
        native snap, Win+Up or a restore the page did not ask for."""
        return {"ok": True, "maximized": self._window_is_maximized()}

    def window_close(self) -> Dict[str, Any]:
        """Close the app (the ``×`` button)."""
        window = self._live_window()
        if window is None:
            return {"ok": False, "error": "no window"}
        try:
            # destroy() is @_shown_call and Invokes Close() on the UI thread,
            # so it cannot deadlock the WebView2 message loop.
            window.destroy()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def window_begin_resize(self, edge: str) -> Dict[str, Any]:
        """Anchor a pointer-drag resize on one edge/corner.

        The page captures the pointer, then calls :meth:`window_resize_step`
        once per animation frame; the step reads the *physical* cursor and
        window rect here, so a 125 % / 150 % display can never make the edge
        drift away from the pointer.
        """
        if os.name != "nt":
            return {"ok": False, "error": "unsupported platform"}
        direction = str(edge or "").strip().lower()
        if direction not in WINDOW_RESIZE_EDGES:
            return {"ok": False, "error": "unknown edge"}
        if self._maximized:
            return {"ok": False, "error": "window is maximized"}
        hwnd = self._window_hwnd()
        if hwnd is None:
            return {"ok": False, "error": "no window"}
        rect = self._physical_window_rect(hwnd)
        cursor = self._physical_cursor_pos()
        if rect is None or cursor is None:
            return {"ok": False, "error": "no window rect"}
        self._resize = {
            "hwnd": hwnd,
            "direction": direction,
            "cursor": cursor,
            "rect": rect,
            "last": rect,
        }
        return {"ok": True, "direction": direction, "rect": list(rect)}

    def window_resize_step(self) -> Dict[str, Any]:
        """Re-apply the drag from the live cursor (one call per frame)."""
        state = self._resize
        if state is None:
            return {"ok": False, "error": "no resize in progress"}
        hwnd = int(state["hwnd"])
        if not self._is_window(hwnd):
            self._resize = None
            return {"ok": False, "error": "no window"}
        cursor = self._physical_cursor_pos()
        if cursor is None:
            return {"ok": False, "error": "no cursor"}
        start_x, start_y = state["cursor"]
        dx = int(cursor[0]) - int(start_x)
        dy = int(cursor[1]) - int(start_y)
        min_width, min_height = self._window_min_size(hwnd)
        rect = _resize_rect(
            state["rect"], state["direction"], dx, dy, min_width, min_height
        )
        if not self._set_window_rect(hwnd, rect):
            return {"ok": False, "error": "could not resize"}
        state["last"] = rect
        return {"ok": True, "rect": list(rect)}

    def window_resize_end(self) -> Dict[str, Any]:
        """Finish a pointer-drag resize and forget the anchor."""
        state = self._resize
        self._resize = None
        if state is None:
            return {"ok": True}
        return {"ok": True, "rect": list(state.get("last") or state["rect"])}

    # ------------------------------------------------------------------
    # Single-image "Test Image" API (called from JavaScript)
    # ------------------------------------------------------------------
    #: Maps the extractor's result ``type`` onto the badge labels used by the
    #: Test Image view (``OK`` / ``TRUNC`` / ``NAME`` / ``ADDR`` / ``FAILED``).
    _STATUS_LABELS = {
        "OK": "OK",
        "TRUNC": "TRUNC",
        "FALLBACK_NAME": "NAME",
        "FALLBACK_ADDRESS": "ADDR",
        "FAILED": "FAILED",
    }

    def select_image(self) -> Optional[str]:
        """Open a native file picker and return the chosen image path.

        Returns ``None`` when the user cancels the dialog — the UI treats that
        as a no-op and shows no error.
        """
        window = self._window or (webview.windows[0] if webview.windows else None)
        if window is None:
            return None
        try:
            selection = window.create_file_dialog(
                webview.FileDialog.OPEN,
                file_types=(
                    "Image Files (*.jpg;*.jpeg;*.png)",
                    "All Files (*.*)",
                ),
            )
        except Exception as exc:  # pragma: no cover - platform dependent
            self.logger.warning("select_image failed: %s", exc)
            return None

        if not selection:
            return None
        if isinstance(selection, (list, tuple)):
            return str(selection[0]) if selection else None
        return str(selection)

    def get_image_data_url(self, image_path: str) -> Optional[str]:
        """Return a base64 ``data:`` URL for the preview ``<img>``.

        The dashboard is served from pywebview's internal HTTP server, from
        which Chromium blocks ``file://`` sub-resources, so the preview cannot
        point at the raw path.  A data URL renders from any origin.
        """
        path = str(image_path or "").strip()
        if not path or not os.path.isfile(path):
            return None
        try:
            mime = mimetypes.guess_type(path)[0] or "image/png"
            with open(path, "rb") as fh:
                encoded = base64.b64encode(fh.read()).decode("ascii")
            return f"data:{mime};base64,{encoded}"
        except Exception as exc:
            self.logger.warning("get_image_data_url failed for %s: %s", path, exc)
            return None

    def test_image(self, image_path: str) -> Dict[str, Any]:
        """OCR + extract a single user-picked image.

        The heavy work runs on a background thread (so the window stays
        responsive while the JavaScript promise is pending) and the finished
        result is handed straight back to the UI.

        Always returns a dict: either the requested keys
        (``success/raw_text/confidence/order_id/name/address/status``) or
        ``{"success": False, "error": "..."}``.
        """
        path = str(image_path or "").strip()
        if not path:
            return {"success": False, "error": "No image selected."}
        if not os.path.isfile(path):
            return {"success": False, "error": f"File not found: {path}"}

        box: Dict[str, Any] = {}
        done = threading.Event()

        def _work() -> None:
            try:
                box.update(self._run_image_test(path))
            except Exception as exc:  # pragma: no cover - defensive
                self.logger.exception("test_image failed")
                box.update({"success": False, "error": str(exc)})
            finally:
                done.set()

        threading.Thread(
            target=_work, name="OrderCartTestImage", daemon=True
        ).start()

        if not done.wait(timeout=300):
            return {"success": False, "error": "Timed out while processing the image."}
        return box or {"success": False, "error": "Unknown error."}

    def _run_image_test(self, path: str) -> Dict[str, Any]:
        """Worker body: run OCR on ``path`` then the field extractor."""
        # Imported lazily so launching the app stays fast (the OCR stack loads
        # on first use).
        from extractor.parser import extract_fields
        from extractor.rules import Rules
        from ocr.engine import build_engine

        ocr_cfg = (self.config.get("ocr", {}) or {})
        upscale = int(ocr_cfg.get("upscale_factor", 1) or 1)

        self._emit_log(f"Test Image → OCR: {os.path.basename(path)}")
        engine = build_engine(
            self.config,
            cache_dir=os.path.join(self.folders["assets"], ".ocr_cache"),
        )
        ocr = engine.run_on_file(path, upscale_factor=upscale)

        # Capture the *full* raw OCR text in logs/ordercart.log so a real
        # screenshot's text can be retrieved (the Test Image panel shows it, but
        # it cannot be reliably copied out of the webview).
        raw_text = ocr.text or ""
        self.logger.info(
            "event=test_image_ocr image=%s chars=%d raw=%s",
            os.path.basename(path),
            len(raw_text),
            json.dumps(raw_text, ensure_ascii=False),
        )

        if ocr.error and not (ocr.text or "").strip():
            self._emit_log(f"ERROR: OCR failed — {ocr.error}")
            return {"success": False, "error": f"OCR failed: {ocr.error}"}

        rules = Rules.from_config(self.config)
        fields = extract_fields(raw_text, "", rules)

        # The same priority the run uses: the order id first, else the
        # customer name, else the address.  In the "all" mode the details are
        # added as well, so the panel shows the complete picture.
        if (self.config.get("extraction", {}) or {}).get("collect") == "all":
            if not fields.get("name") or not fields.get("address"):
                from extractor.parser import find_customer_details

                name, address = find_customer_details(raw_text, rules)
                if name and not fields.get("name"):
                    fields["name"] = name
                if address and not fields.get("address"):
                    fields["address"] = address

        raw_type = str(fields.get("type") or "FAILED").upper()
        status = self._STATUS_LABELS.get(raw_type, "FAILED")

        # Record the extractor's decision too, so the log explains *why* an id
        # was or was not emitted (label tried, partial flag, ambiguity).
        self.logger.info(
            "event=test_image_extract image=%s status=%s order_id=%r partial=%s "
            "ambiguous=%s source=%s",
            os.path.basename(path),
            status,
            fields.get("order_id") or "",
            bool(fields.get("partial")),
            bool(fields.get("ambiguous")),
            fields.get("source") or "",
        )

        self._emit_log(
            "Test Image → %s (order_id=%s, ocr_conf=%.2f)"
            % (status, fields.get("order_id") or "—", float(ocr.confidence or 0.0))
        )

        return {
            "success": True,
            "raw_text": raw_text,
            "confidence": round(float(ocr.confidence or 0.0), 4),
            "order_id": str(fields.get("order_id") or ""),
            "name": str(fields.get("name") or ""),
            "address": str(fields.get("address") or ""),
            "status": status,
        }

    # ------------------------------------------------------------------
    # Config persistence (same pattern as main_tk.py)
    # ------------------------------------------------------------------
    def _reload_config(self) -> None:
        """Re-read ``config.yaml`` (another process may have rewritten it)."""
        self.config = load_config(self._config_path())
        self._config_problems = validate_config(self.config)

    def _persist_config(self, **fields: Any) -> bool:
        """Write the given settings back into ``config.yaml``.

        Only the named fields are written — the file on disk is the source of
        truth for everything else.  Writing the whole in-memory snapshot
        instead would silently undo a change made to the file after the app
        was started.

        When ``ruamel.yaml`` is installed the file is rewritten as a
        *round-trip* document, so the guidance comments in ``config.yaml``
        survive the first Save.  Both writers validate and back up the file
        first; a corrupt ``config.yaml`` is never overwritten with defaults.

        Returns ``True`` only when the new content reached the disk.  Callers
        must roll back their in-memory change and report the failure.
        """
        path = self._config_path()
        problem = config_file_error(path)
        if problem:
            self.logger.error(
                "Refusing to save config.yaml: %s. The existing file was left "
                "untouched.", problem
            )
            return False

        doc = load_round_trip(path)
        if doc is not None:
            try:
                for key, value in fields.items():
                    if key == "collect":
                        doc.setdefault("extraction", {})["collect"] = value
                    elif key == "processing" and isinstance(value, dict):
                        doc.setdefault("processing", {}).update(value)
                    elif key == "ocr" and isinstance(value, dict):
                        if not isinstance(doc.get("ocr"), dict):
                            doc["ocr"] = {}
                        doc["ocr"].update(value)
                    elif key == "labels" and isinstance(value, dict):
                        doc.setdefault("labels", {}).update(value)
                    elif key == "setup" and isinstance(value, dict):
                        doc.setdefault("setup", {}).update(value)
                    elif key == "auto_reply" and isinstance(value, dict):
                        doc.setdefault("auto_reply", {}).update(value)
                    else:
                        doc.setdefault("whatsapp_api", {})[key] = value
                if dump_round_trip(path, doc):
                    return True
                self.logger.warning(
                    "Could not rewrite config.yaml with ruamel; falling back "
                    "to PyYAML."
                )
            except Exception as exc:  # pragma: no cover - defensive
                self.logger.warning("Could not save config.yaml: %s", exc)

        try:
            import yaml
        except ImportError:  # pragma: no cover
            self.logger.error("Could not save config.yaml: PyYAML is missing.")
            return False
        try:
            cfg = load_config(path)
            for key, value in fields.items():
                if key == "collect":
                    cfg.setdefault("extraction", {})["collect"] = value
                elif key == "processing" and isinstance(value, dict):
                    cfg.setdefault("processing", {}).update(value)
                elif key == "ocr" and isinstance(value, dict):
                    if not isinstance(cfg.get("ocr"), dict):
                        cfg["ocr"] = {}
                    cfg["ocr"].update(value)
                elif key == "labels" and isinstance(value, dict):
                    cfg.setdefault("labels", {}).update(value)
                elif key == "setup" and isinstance(value, dict):
                    cfg.setdefault("setup", {}).update(value)
                elif key == "auto_reply" and isinstance(value, dict):
                    cfg.setdefault("auto_reply", {}).update(value)
                else:
                    cfg.setdefault("whatsapp_api", {})[key] = value
            return atomic_write_config(
                path,
                lambda fh: yaml.safe_dump(
                    cfg, fh, sort_keys=False, allow_unicode=True
                ),
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.warning("Could not save config.yaml: %s", exc)
            return False

    # ------------------------------------------------------------------
    # Worker (mirrors main_tk.py — heavy imports inside the thread)
    # ------------------------------------------------------------------
    def _worker_main(self, start: int, end: int, output: str, output_format: str,
                     dry_run: bool, reprocess: bool = False) -> None:
        run_start_time = time.time()
        self._run_start_time = run_start_time
        self._term_pac.start()
        try:
            accounts = self._enabled_accounts()
            if not accounts:
                self._emit_log("ERROR: no WhatsApp account is ticked — "
                                "pick one in Settings.")
                return

            self._emit_log("Loading OCR engine (first run may take a moment)…")
            if dry_run:
                self._emit_log("DRY RUN — nothing will be written and no state recorded.")
            if reprocess:
                self._emit_log(
                    "REPROCESS — chats that were already done are scanned again "
                    "(the output rows are written again, duplicates are skipped)."
                )
            self._failed_count = 0
            # The ticked names are confirmed individually when the list answer
            # misses one: a session that is being restarted can drop out of a
            # single /api/sessions answer, and that is not a deletion.
            statuses = self._session_statuses(
                required=[a["name"] for a in accounts]
            )
            if not statuses:
                self._emit_log(
                    "ERROR: the WhatsApp engine did not answer — no session is "
                    "known. Start it (the badge in the header) and run again."
                )
                return

            # Say which account(s) this run uses *before* it starts: the seller
            # may have two phones linked and needs to know which one is ticked.
            def _describe(account: Dict[str, Any]) -> str:
                status = str(statuses.get(account["name"]) or "not on the server")
                return "%s (%s, %s)" % (
                    account["label"], account["name"], status
                )

            self._emit_log(
                "Collecting from %d WhatsApp account(s): %s"
                % (len(accounts), ", ".join(_describe(a) for a in accounts))
            )
            for account in accounts:
                self.logger.info(
                    "event=account_selected name=%s label=%s status=%s",
                    account["name"],
                    account["label"],
                    statuses.get(account["name"]) or "missing",
                )

            for account in accounts:
                if self._control.should_stop():
                    self._emit_log("— Stopped before the next account —")
                    break

                # An account that is not linked yet cannot be scanned — say so
                # and move on instead of failing the whole run.  A session the
                # server does not have at all is *not* re-created here: the
                # seller deleted it in WAHA on purpose, and a run that brought
                # it back would make a dead account look alive again (Add in
                # Settings → Accounts re-creates it, on purpose).
                status = str(statuses.get(account["name"], "") or "").upper()
                if not status:
                    self._emit_log(
                        f"— {account['label']} ({account['name']}) is not on the "
                        "WhatsApp server — skipping it. Add it again in "
                        "Settings → Accounts."
                    )
                    self.logger.info(
                        "event=account_missing name=%s label=%s",
                        account["name"], account["label"],
                    )
                    continue
                if status and status not in ("WORKING", "STARTED", "STARTING"):
                    self._emit_log(
                        f"— {account['label']} ({account['name']}) is not linked "
                        f"yet ({status}) — skipping it. Link it in Settings."
                    )
                    continue

                self._emit_log("")
                self._emit_log(
                    "═══ %s  (%s, %s) ═══"
                    % (account["label"], account["name"], status)
                )
                self._run_one_account(
                    account, start, end, output, output_format, dry_run, reprocess
                )
        except Exception as exc:
            self.logger.exception("Worker crashed")
            self._emit_log(f"ERROR: {exc}")
            self._emit_log("Hint: check the WhatsApp engine (neonize or WAHA) is "
                           "running and logs/ordercart.log for details.")
        finally:
            self._term_pac.finish()
            self._control = RunControl()  # fresh for the next run
            self._running.clear()
            self._paused.clear()
            self._emit_running()

    def _run_one_account(self, account: Dict[str, Any], start: int, end: int,
                         output: str, output_format: str, dry_run: bool,
                         reprocess: bool) -> None:
        """Run one WhatsApp account (one WAHA session) over the range."""
        if not hasattr(self, "_run_start_time"):
            self._run_start_time = time.time()
        from core.orchestrator import Orchestrator

        orch = Orchestrator.from_config(
            self.config,
            output_path=output,
            output_format=output_format,
            state_path=os.path.join(self.folders["state"], "state.db"),
            assets_dir=os.path.join(self.folders["assets"]),
            logs_dir=os.path.join(self.folders["logs"]),
            review_dir=os.path.join(self.folders["review"]),
            failed_dir=os.path.join(self.folders["failed"]),
            session_name=account["name"],
            # Every account gets its own slice of the resume state, so an id
            # that was already done for one account is still scanned for the
            # next one.
            state_scope=account["name"],
            dry_run=dry_run,
            control=self._control,
        )
        orch.log_callback = self._emit_log
        orch.progress_callback = self._on_orchestrator_progress

        # neonize connects lazily: pair once in Settings, then every run reads
        # the fast local store and waits for the first history sync.
        ensure = getattr(orch.api, "ensure_connected", None)
        if callable(ensure):
            try:
                ensure()
            except Exception as exc:
                self.logger.warning("event=neon_connect_failed account=%s error=%s",
                                    account["name"], exc)
                self._emit_log(
                    f"ERROR: could not connect WhatsApp account "
                    f"{account['name']}: {exc}"
                )
                try:
                    orch.close()
                except Exception:
                    pass
                return

        summary = orch.run(start, end, reprocess=reprocess, dry_run=dry_run)
        self._emit_stats(summary.processed, summary.order_id_count,
                         summary.failed + summary.missing + summary.no_image)

        self._emit_log("")
        for line in summary.report().splitlines():
            self._emit_log(line)

        review_count = 0
        try:
            review_count = len(summary.review_rows())
        except Exception:
            pass
        if review_count:
            self._emit_log(
                f"— {review_count} id(s) need review (TRUNC/FAILED) — "
                "check review/ folder."
            )

        # Screenshots that carried no id, no name and no address.
        failed_images = int(getattr(orch, "failed_images", 0) or 0)
        skipped_pictures = int(getattr(orch, "skipped_pictures", 0) or 0)
        no_id_images = int(getattr(orch, "no_id_images", 0) or 0)
        outgoing_images = int(getattr(orch, "outgoing_images_skipped", 0) or 0)
        self._failed_count += failed_images
        if failed_images:
            self._emit_log(
                f"— {failed_images} picture(s) had no order id, name or "
                "address — check the failed/ folder."
            )
        if skipped_pictures:
            self._emit_log(
                f"— {skipped_pictures} picture(s) were not order screens "
                "(product photos) — skipped."
            )
        if no_id_images:
            self._emit_log(
                f"- {no_id_images} picture(s) had no order id (a name or "
                "an address was found instead)."
            )
        if outgoing_images:
            self._emit_log(
                f"- {outgoing_images} picture(s) you sent were skipped "
                "(only incoming screenshots are scanned)."
            )

        orch.close()
        self.logger.info(
            "Run finished for account %s in %.1fs (processed=%d, ok=%d, failed=%d)",
            account["name"], summary.duration, summary.processed,
            summary.successful, summary.failed,
        )

    def _on_orchestrator_progress(self, result, index: int, total: int) -> None:
        """Called once per processed chat — pushes live stats to the KPI cards."""
        elapsed = time.time() - self._run_start_time if hasattr(self, '_run_start_time') else 0.0
        self._term_pac.render(index, total)
        self._emit_progress(index, total, elapsed)
        if result.skipped:
            return
        self._counts["total"] += 1
        status = str(getattr(result, "status", "") or "").upper()
        if status in _SUCCESS_STATUSES:
            # The KPI is labelled "Order IDs extracted": a chat that carried
            # five screenshots must add five, not one.  A name / address
            # fallback still produced one output row.
            self._counts["success"] += len(getattr(result, "order_ids", []) or []) or 1
        elif status in _FAILED_STATUSES:
            self._counts["failed"] += 1
        self._emit_stats(self._counts["total"], self._counts["success"], self._counts["failed"])

        # Remember the review flags for the Orders "Needs review" filter.
        try:
            iid = str(getattr(result, "internal_id", "") or "").strip()
            if iid:
                self._review_flags[iid] = {
                    "ambiguous": bool(getattr(result, "ambiguous", False)),
                    "partial": bool(getattr(result, "partial", False)),
                    # "MULTI: names differ" / "MULTI: name missing" /
                    # "MULTI: no name" - shown next to the status badge so the
                    # seller knows which check the row needs.
                    "reason": str(getattr(result, "review_reason", "") or ""),
                }
        except Exception:  # pragma: no cover - defensive, never break a run
            pass

        # Push the freshly extracted order to the live "Latest orders" preview immediately
        try:
            oids = getattr(result, "order_ids", []) or []
            if not oids and getattr(result, "order_id", None):
                oids = [result.order_id]
            for oid in (oids or [""]):
                payload = {
                    "internal_id": str(getattr(result, "internal_id", "") or ""),
                    "order_id": str(oid or ""),
                    "name": str(getattr(result, "name", "") or ""),
                    "address": str(getattr(result, "address", "") or ""),
                    "status": str(getattr(result, "status", "OK") or "OK"),
                    "timestamp": getattr(result, "timestamp", "") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "duration": round(float(getattr(result, "duration", 0.0) or 0.0), 2),
                    "ambiguous": bool(getattr(result, "ambiguous", False)),
                    "review_reason": str(getattr(result, "review_reason", "") or ""),
                }
                self._js(f"prependRecentOrder({json.dumps(payload)})")
        except Exception:  # pragma: no cover - defensive
            pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _enable_dpi_awareness() -> None:
    """Become DPI-aware *before* the window is created.

    pywebview only calls ``SetProcessDPIAware()`` once the GUI starts, which is
    too late: the WinForms window is created at 96-dpi coordinates while
    WebView2 then renders at the monitor scale.  On a 125 % display the page
    ends up laid out 25 % wider than the window — the right edge is cut off and
    every label looks small.  Calling this first makes the window, the WebView2
    control and the CSS viewport agree.
    """
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # per-monitor
        except Exception:                                    # older Windows
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # pragma: no cover - never block start-up on this
        pass


def _style_native_window(window, set_attribute=None) -> None:
    """Round the Windows frame and match its title bar to the dark page."""
    if os.name != "nt":
        return
    try:
        import ctypes

        if set_attribute is None:
            set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        handle = window.native.Handle.ToInt32()
        # DWM color values are COLORREFs: 0x00BBGGRR.
        for attribute, value in (
            (20, 1),          # immersive dark mode
            (33, 2),          # DWMWCP_ROUND
            (34, 0x000B0908), # border: #08090B
            (35, 0x000B0908), # caption: #08090B
            (36, 0x00F0EAE7), # caption text: #E7EAF0
        ):
            setting = ctypes.c_int(value)
            set_attribute(handle, attribute, ctypes.byref(setting), ctypes.sizeof(setting))
    except Exception:  # pragma: no cover - older Windows / non-WinForms backend
        pass


def _default_window_size() -> tuple[int, int]:
    """A window that fits the work area, in *logical* pixels.

    1440×900 is the comfortable size on a 1920×1200 / 125 % desktop (the
    layout is designed for ~1080 × 800 CSS px next to the two left columns);
    on a smaller or scaled desktop it shrinks so nothing opens off-screen.
    """
    try:
        import ctypes

        user32 = ctypes.windll.user32
        try:
            dpi = user32.GetDpiForSystem() or 96
        except Exception:
            dpi = 96
        scale = dpi / 96.0
        logical_w = user32.GetSystemMetrics(0) / scale
        logical_h = user32.GetSystemMetrics(1) / scale
        return (
            min(1440, max(1000, int(logical_w * 0.90))),
            min(900, max(640, int(logical_h * 0.90))),
        )
    except Exception:  # pragma: no cover - defensive
        return (1200, 800)


def run_self_test(target: str = "") -> int:
    """``OrderCart.exe --self-test``: prove a shipped copy is usable.

    The release pipeline runs this **from the extracted ZIP**, so it exercises
    the exact start-up path a customer's double-click takes - app folder, data
    folder, the writable subfolders, the config, the resume database, the
    bundled ``ui/``, the licence core and the asset manifest - without opening
    a window, starting WhatsApp or needing a licence key.

    A windowed (``--noconsole``) exe has no ``sys.stdout``, so the report is
    always written to a JSON file (``--self-test=<path>``, default
    ``<data>/selftest.json``) and printed only when a console exists.
    Answers 0 when every *required* check passed, 1 otherwise.
    """
    report: Dict[str, Any] = {
        "ok": False,
        "app": APP_TITLE,
        "version": APP_VERSION,
        "app_dir": ROOT,
        "data_dir": "",
        "checks": [],
    }

    def check(name: str, fn: Any, *, required: bool = True) -> None:
        entry: Dict[str, Any] = {"name": name, "required": bool(required)}
        try:
            entry["detail"] = fn()
            entry["ok"] = True
        except Exception as exc:
            entry["ok"] = False
            entry["error"] = f"{type(exc).__name__}: {exc}"
        report["checks"].append(entry)

    data_dir = ""

    def _data_folder() -> str:
        nonlocal data_dir
        data_dir = app_paths.get_data_dir(ROOT)
        report["data_dir"] = data_dir
        if not os.path.isdir(data_dir):
            raise RuntimeError(f"missing folder: {data_dir}")
        if not app_paths.is_writable_dir(data_dir):
            raise RuntimeError(f"not writable: {data_dir}")
        return {
            "portable": app_paths.data_dir_is_portable(ROOT),
            "path": data_dir,
        }

    def _folders() -> Dict[str, str]:
        folders = ensure_dirs(data_dir or app_paths.get_data_dir(ROOT))
        missing = [name for name, path in folders.items() if not os.path.isdir(path)]
        if missing:
            raise RuntimeError("missing subfolders: " + ", ".join(missing))
        return folders

    def _config() -> Dict[str, Any]:
        config = load_config(os.path.join(data_dir, "config.yaml"))
        for key in ("whatsapp_api", "extraction", "output", "processing"):
            if not isinstance(config.get(key), dict):
                raise RuntimeError(f"config section missing: {key}")
        return {"problems": validate_config(config)[:5]}

    def _state_db() -> str:
        from state.state import StateStore

        path = os.path.join(data_dir, "state", "selftest.db")
        store = StateStore(path, scope="selftest")
        try:
            store.mark_processed(1, {"status": "OK", "internal_id": 1})
            if not store.is_processed(1):
                raise RuntimeError("the resume store did not keep the row")
        finally:
            store.close()
        try:
            os.unlink(path)
        except OSError:
            pass
        return "sqlite ok"

    def _ui() -> Dict[str, int]:
        ui = _ui_dir()
        sizes = {}
        for name in ("index.html", "app.js", "style.css"):
            path = os.path.join(ui, name)
            if not os.path.isfile(path):
                raise RuntimeError(f"missing UI file: {path}")
            sizes[name] = os.path.getsize(path)
            if sizes[name] < 512:
                raise RuntimeError(f"empty UI file: {path}")
        return sizes

    def _licence_core() -> str:
        import client_guard.verifier as verifier  # noqa: F401 (import check)
        from msguard.hwid import pc_id

        value = str(pc_id(os.path.join(data_dir, "state")) or "")
        if len(value) < 8:
            raise RuntimeError("the PC id could not be computed")
        return "licence core ok"

    def _webview2() -> bool:
        import setup_check

        return bool(setup_check.webview2_installed())

    def _local_ocr() -> Dict[str, Any]:
        """Report whether the local-first OCR path is active.

        A missing WinRT projection or language pack is not a build failure:
        the app then runs in Lens-fallback mode, exactly like a stripped
        Windows 10 install.
        """
        try:
            from ocr.win_ocr import status as win_ocr_status

            return win_ocr_status()
        except Exception as exc:
            return {
                "available": False,
                "mode": "lens-fallback",
                "language": "",
                "reason": f"{type(exc).__name__}: {exc}",
            }

    def _integrity() -> str:
        """The real anti-tamper verdict, not just its description.

        ``describe()`` never raises, so it used to turn a failed verdict into a
        green self-test.  A shipped copy must fail here when the manifest is
        missing, does not pin the security units, or a critical file changed.
        """
        verdict = integrity.preflight(ROOT)
        if not verdict.get("ok"):
            raise RuntimeError(integrity.describe(verdict))
        if not verdict.get("skipped") and not verdict.get("checked"):
            raise RuntimeError(
                f"{integrity.MANIFEST_NAME} lists no files to verify"
            )
        return integrity.describe(verdict)

    check("data folder", _data_folder)
    check("runtime folders", _folders)
    check("config", _config)
    check("resume database", _state_db)
    check("bundled UI", _ui)
    check("licence core", _licence_core)
    check("asset manifest", _integrity)
    check("WebView2 runtime", _webview2, required=False)
    check("local OCR", _local_ocr, required=False)

    report["ok"] = all(
        entry["ok"] for entry in report["checks"] if entry.get("required")
    )

    dest = target or os.path.join(
        data_dir or app_paths.get_data_dir(ROOT), "selftest.json"
    )
    try:
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        with open(dest, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(report, handle, indent=2, sort_keys=True)
            handle.write("\n")
    except OSError:
        pass
    if sys.stdout is not None:  # a windowed build has no console
        try:
            print(json.dumps(report, indent=2, sort_keys=True))
        except Exception:
            pass
    return 0 if report["ok"] else 1


def main() -> None:
    # ``OrderCart.exe --self-test`` / ``--self-test=<path>``: the release
    # pipeline's post-build verification (no window, no WhatsApp, no licence).
    for argument in sys.argv[1:]:
        if argument == "--self-test" or argument.startswith("--self-test="):
            target = argument.partition("=")[2]
            raise SystemExit(run_self_test(target))

    # A portable copy built before the ``data/`` layout keeps its state next to
    # the exe; move it once so an update never costs the customer a rescan.
    try:
        moved = app_paths.migrate_legacy_layout(ROOT)
        if moved:
            print("moved into data/: " + ", ".join(moved))
    except Exception:  # a locked file must never stop the app
        pass

    # Anti-tamper: a shipped build refuses an attached debugger and a licence
    # module that changed after the build (see integrity.py).  A source run is
    # never checked.
    verdict = integrity.preflight(ROOT)
    if not verdict.get("ok"):
        message = integrity.describe(verdict)
        try:
            import setup_check

            setup_check._message_box(message, APP_TITLE, 0x10)  # MB_ICONERROR
        except Exception:
            pass
        raise SystemExit(1)

    _enable_dpi_awareness()

    # The window itself cannot be drawn without the WebView2 runtime, so this
    # one check has to happen before create_window() and ask through a native
    # message box — the HTML UI (with the first-run wizard) does not exist yet.
    import setup_check

    if not setup_check.webview2_installed():
        if setup_check.ask_install_webview2(APP_TITLE):
            setup_check.install_webview2()
        if not setup_check.webview2_installed():
            setup_check.show_webview2_error(APP_TITLE)
            return

    api = Api()

    # The licence gate lives **inside the app window**, not in a separate popup.
    # `guard_startup_gate` used to open a native tkinter activation dialog
    # before the window existed, which made the activation feel like a stray
    # dialog from another program.  Now the window always opens and the page's
    # own `#auth-overlay` asks for the key, so activation is part of OrderCart.
    #
    # `guard_startup_check()` runs the one online verdict (and seals it for the
    # run gate) without drawing anything; it answers True/False and never
    # raises, so a licence problem can only hide the dashboard, never the app.
    try:
        api.guard_startup_check()
    except Exception as exc:  # a licence check must never stop the window opening
        api.logger.warning("licence: start-up check failed: %s", exc)
    api.start_guard_monitor()

    ui_index = os.path.join(_ui_dir(), "index.html")
    width, height = _default_window_size()

    # Frameless: the page draws the whole frame (one rounded card, no native
    # title bar and no second border).  `easy_drag=False` keeps the page's own
    # controls clickable — only the `.pywebview-drag-region` strip moves the
    # window — and `resizable=True` stays on, because the eight edge handles in
    # the UI drive Api.window_begin_resize / window_resize_step (SetWindowPos).
    window = webview.create_window(
        APP_TITLE,
        ui_index,
        js_api=api,
        width=width,
        height=height,
        min_size=(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT),
        background_color="#08090B",
        frameless=True,
        easy_drag=False,
        resizable=True,
    )
    if window is None:  # pragma: no cover - create_window only fails on a dead GUI stack
        raise RuntimeError("could not create the OrderCart window")
    api.bind_window(window)
    window.events.shown += lambda: _style_native_window(window)

    def _startup_release_check() -> None:
        # Background thread + 5 s timeout, never the UI thread.  A disabled /
        # check_on_start=false config is handled inside the method.
        api.check_release_updates(False)

    def _start_recheck_timer() -> None:
        """Re-check periodically so a long-running app still self-updates.

        The customer may leave OrderCart open for days; without this the only
        check is the one at startup.  The timer is a daemon thread, so it never
        keeps the process alive, and it is cancelled when the window closes.
        """
        cfg = api._update_config()
        if not cfg["enabled"]:
            return
        interval = float(cfg["auto_check_hours"]) * 3600.0

        def loop() -> None:
            while not api._recheck_stop.wait(interval):
                try:
                    api.check_release_updates(True)
                except Exception:  # a probe must never kill the timer
                    pass

        timer = threading.Thread(
            target=loop, name="release-update-recheck", daemon=True
        )
        api._recheck_thread = timer
        timer.start()

    window.events.loaded += _startup_release_check
    window.events.loaded += _start_recheck_timer
    webview.start(
        # Never in a shipped build: this flag also gates DevTools, F12 /
        # Ctrl+Shift+I and the right-click context menu in WebView2.
        debug=_devtools_enabled(),
        icon=os.path.join(_ui_dir(), "app.ico"),
    )

    # neonize's Go core owns a non-daemon worker thread; closing the window
    # must stop the sockets or the process lingers invisibly.  Close the store
    # cleanly, then do not let a wedged native call keep the exe alive.
    api._recheck_stop.set()
    try:
        from whatsapp.neonize_client import close_all

        close_all()
    except Exception:
        pass
    try:
        logging.shutdown()
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
