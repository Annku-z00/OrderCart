"""Make the project root importable when running ``pytest`` from anywhere."""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture(autouse=True)
def _never_open_files(monkeypatch):
    """Stop a test run from popping real Notepad / Excel / Explorer windows.

    ``Api.export_orders_as``, ``Api.generate_labels``, ``open_logs_folder`` and
    the other helpers all call ``os.startfile`` as a convenience *after* the
    file is written — the app is meant to show the seller the result.  Under
    ``pytest`` that convenience is pure noise: the ``.txt`` exports launched
    Notepad, the ``.xlsx`` / ``.csv`` ones launched Excel, and a full test run
    left a desktop full of windows pointing at ``pytest-of-*`` temp files.

    A test that wants to *assert* the open (``test_web_updates``,
    ``test_labels``) still can — its own ``monkeypatch.setattr`` replaces this
    no-op for the duration of that test.
    """
    if hasattr(os, "startfile"):
        monkeypatch.setattr(os, "startfile", lambda *args, **kwargs: None)
    yield
