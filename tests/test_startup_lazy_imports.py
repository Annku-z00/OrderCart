"""
tests/test_startup_lazy_imports.py
==================================

The window must open without paying for the network / OCR / spreadsheet stack.

``main_web`` imports :mod:`core.control` (a small threading helper) instead of
:mod:`core.orchestrator`, so ``requests``, ``whatsapp``, ``pandas``, ``cv2``
and ``reportlab`` are only loaded when a run, an account refresh, an OCR call
or an export actually needs them.  Measured start-up import: ~340 ms instead
of ~910 ms.

The check runs in a subprocess on purpose: the pytest process itself imports
the orchestrator (through the other test modules), so an in-process assertion
would always see ``requests`` in ``sys.modules``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Modules the GUI must not import before the first RUN / export.
HEAVY_MODULES = (
    "pandas",
    "requests",
    "cv2",
    "reportlab",
    "ocr",
    "whatsapp",
    "core.orchestrator",
)


def _run(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_importing_the_gui_does_not_load_the_network_or_ocr_stack():
    """``import main_web`` stays light — no requests, no pandas, no opencv."""
    code = (
        "import sys, main_web; "
        f"heavy = [m for m in {HEAVY_MODULES!r} if m in sys.modules]; "
        "print(','.join(heavy))"
    )
    proc = _run(code)
    assert proc.returncode == 0, proc.stderr
    loaded = [name for name in proc.stdout.strip().split(",") if name]
    assert loaded == [], f"main_web imported heavy modules at start-up: {loaded}"


def test_core_control_is_importable_without_the_orchestrator():
    """The package still exposes ``core.control.RunControl`` and ``core.<name>``."""
    code = (
        "import sys; "
        "from core.control import RunControl; "
        "assert 'core.orchestrator' not in sys.modules; "
        "control = RunControl(); control.pause(); assert control.paused; "
        "from core import Orchestrator; "
        "assert Orchestrator.__name__ == 'Orchestrator'; "
        "print('ok')"
    )
    proc = _run(code)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
