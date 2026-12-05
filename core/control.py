"""
core/control.py
===============

The pause / resume / stop flags shared by the GUIs (``main_web.py``,
``main_tk.py``) and the orchestrator worker.

Kept in its own tiny module — no network, no OCR, no config — so the desktop
window can construct a :class:`RunControl` and draw itself without importing
``core.orchestrator`` and, through it, the whole ``requests`` /
``whatsapp.api_client`` stack.  ``core.orchestrator`` re-exports the class for
backwards compatibility, so existing imports keep working.
"""

from __future__ import annotations

import threading
import time


class RunControl:
    """Thread-safe pause / resume / stop flags for the worker thread."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._pause = threading.Event()

    # -- stop ----------------------------------------------------------
    def request_stop(self) -> None:
        self._stop.set()
        # A paused loop must wake up to notice the stop request.
        self._pause.clear()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def should_stop(self) -> bool:
        return self._stop.is_set()

    # -- pause ---------------------------------------------------------
    def pause(self) -> None:
        if not self._stop.is_set():
            self._pause.set()

    def resume(self) -> None:
        self._pause.clear()

    def toggle_pause(self) -> bool:
        """Flip the paused state and return the *new* paused value."""
        if self._pause.is_set():
            self.resume()
            return False
        self.pause()
        return True

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    # -- blocking helper ----------------------------------------------
    def wait_if_paused(self, poll: float = 0.1) -> bool:
        """Block while paused. Returns ``True`` if a stop was requested."""
        while self._pause.is_set() and not self._stop.is_set():
            time.sleep(poll)
        return self._stop.is_set()

    def reset(self) -> None:
        self._stop.clear()
        self._pause.clear()
