from __future__ import annotations

import ctypes
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import main_web

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(os.name != "nt", reason="Windows DWM styling")
def test_native_window_is_round_and_dark() -> None:
    calls = []

    def set_attribute(handle, attribute, raw_value, size) -> None:
        value = ctypes.cast(raw_value, ctypes.POINTER(ctypes.c_int)).contents.value
        calls.append((handle, attribute, value, size))

    handle = SimpleNamespace(ToInt32=lambda: 1234)
    window = SimpleNamespace(native=SimpleNamespace(Handle=handle))
    main_web._style_native_window(window, set_attribute)

    assert calls == [
        (1234, 20, 1, 4),
        (1234, 33, 2, 4),
        (1234, 34, 0x000B0908, 4),
        (1234, 35, 0x000B0908, 4),
        (1234, 36, 0x00F0EAE7, 4),
    ]


@pytest.mark.skipif(os.name != "nt", reason="Windows DWM styling")
def test_native_window_styling_never_blocks_startup() -> None:
    def fail(*args) -> None:
        raise OSError("unsupported DWM attribute")

    handle = SimpleNamespace(ToInt32=lambda: 1234)
    window = SimpleNamespace(native=SimpleNamespace(Handle=handle))
    main_web._style_native_window(window, fail)


def test_styling_runs_when_the_native_window_is_shown() -> None:
    source = (ROOT / "main_web.py").read_text(encoding="utf-8")
    assert "window.events.shown += lambda: _style_native_window(window)" in source
    assert source.index("window.events.shown +=") < source.index("webview.start(")
