"""Frameless window chrome: Minimize / Maximize / Close + 8-way resize.

The page draws the whole frame, so Windows never sends a titled window's
non-client hit-tests.  These tests pin the pure rect math (maximize on
``rcWork`` so the taskbar survives, minimum-size clamping with a pinned
opposite edge) and the markup/JS contract that keeps the three window buttons
clickable and the resize handles off the Close button.
"""

from __future__ import annotations

import os

import pytest

import main_web
from main_web import (
    WINDOW_MIN_HEIGHT,
    WINDOW_MIN_WIDTH,
    _clamp_window_rect,
    _default_restore_rect,
    _maximize_rect,
    _resize_rect,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class TestMaximizeRect:
    def test_uses_the_work_area_not_the_whole_monitor(self):
        # rcWork already excludes the taskbar; the window fills exactly that.
        assert _maximize_rect((0, 0, 1920, 1040)) == (0, 0, 1920, 1040)

    def test_keeps_a_secondary_monitor_origin(self):
        # A monitor left of / above the primary has a negative origin.
        assert _maximize_rect((-1920, 0, 0, 1040)) == (-1920, 0, 1920, 1040)
        assert _maximize_rect((0, -1080, 1920, 0)) == (0, -1080, 1920, 1080)

    def test_never_returns_a_zero_size(self):
        assert _maximize_rect((10, 20, 10, 20)) == (10, 20, 1, 1)


class TestResizeRect:
    START = (100, 100, 800, 600)

    def test_right_and_bottom_only_grow_the_size(self):
        assert _resize_rect(self.START, "right", 50, 0, 400, 300) == (100, 100, 850, 600)
        assert _resize_rect(self.START, "bottom", 0, 40, 400, 300) == (100, 100, 800, 640)

    def test_left_and_top_move_the_origin_with_the_edge(self):
        assert _resize_rect(self.START, "left", 30, 0, 400, 300) == (130, 100, 770, 600)
        assert _resize_rect(self.START, "top", 0, 20, 400, 300) == (100, 120, 800, 580)

    def test_corners_apply_both_axes(self):
        assert _resize_rect(self.START, "topleft", 30, 20, 400, 300) == (130, 120, 770, 580)
        assert _resize_rect(self.START, "bottomright", 40, 30, 400, 300) == (100, 100, 840, 630)

    def test_minimum_size_pins_the_opposite_edge(self):
        # Dragging the left edge past the minimum must not move the right edge
        # (100 + 800 = 900) and must not collapse the width below 400.
        rect = _resize_rect(self.START, "left", 700, 0, 400, 300)
        assert rect == (500, 100, 400, 600)
        assert rect[0] + rect[2] == self.START[0] + self.START[2]

        # Same for the top edge: the bottom edge (100 + 600 = 700) stays put.
        rect = _resize_rect(self.START, "top", 0, 550, 400, 300)
        assert rect == (100, 400, 800, 300)
        assert rect[1] + rect[3] == self.START[1] + self.START[3]

    def test_minimum_size_clamps_a_shrinking_right_or_bottom_edge(self):
        assert _resize_rect(self.START, "right", -500, 0, 400, 300) == (100, 100, 400, 600)
        assert _resize_rect(self.START, "bottom", 0, -500, 400, 300) == (100, 100, 800, 300)


class TestRestoreRect:
    WORK = (0, 0, 1920, 1040)

    def test_a_normal_rect_is_restored_verbatim(self):
        saved = (120, 90, 1200, 800)
        assert _clamp_window_rect(saved, WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT, self.WORK) == saved

    def test_a_rect_below_the_minimum_is_grown(self):
        assert _clamp_window_rect((100, 100, 500, 300), WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT) == (
            100, 100, WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT,
        )

    def test_an_offscreen_rect_is_pulled_back_onto_the_monitor(self):
        rect = _clamp_window_rect((-3000, -2000, 1200, 800), WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT, self.WORK)
        assert rect == (-1080, 0, 1200, 800)
        # The title strip is reachable: at least 120 px of the window is inside.
        assert rect[0] + rect[2] >= 120
        assert rect[1] == 0


class TestDefaultRestoreRect:
    WORK = (0, 0, 1920, 1040)

    def test_a_natively_maximized_window_restores_centred(self):
        rect = _default_restore_rect(self.WORK, 960, 640)
        x, y, width, height = rect
        assert width == int(1920 * 0.86)
        assert height == int(1040 * 0.86)
        # Centred on the work area, and still inside it.
        assert x == (1920 - width) // 2
        assert y == (1040 - height) // 2
        assert x >= 0 and y >= 0
        assert x + width <= 1920 and y + height <= 1040

    def test_it_never_goes_below_the_minimum_size(self):
        x, y, width, height = _default_restore_rect((0, 0, 900, 500), 960, 640)
        assert (width, height) == (900, 500)
        assert (x, y) == (0, 0)

    def test_without_a_work_area_it_still_answers_a_usable_rect(self):
        rect = _default_restore_rect(None, 960, 640)
        assert rect == (120, 90, 1200, 800)


class TestMaximizedState:
    """``_window_is_maximized`` trusts geometry, not a stale flag."""

    @staticmethod
    def _api(rect, work, maximized=False, restore=None, resizing=None):
        api = main_web.Api.__new__(main_web.Api)
        api._maximized = maximized
        api._restore_rect = restore
        api._resize = resizing
        api._window_hwnd = lambda: 1
        api._physical_window_rect = lambda hwnd: rect
        api._monitor_work_area = lambda hwnd: work
        api._set_native_rounding = lambda hwnd, rounded: None
        return api

    def test_a_geometry_match_reads_as_maximized(self):
        api = self._api((0, 0, 1920, 1040), (0, 0, 1920, 1040))
        assert api._window_is_maximized() is True

    def test_a_native_restore_clears_the_stale_flag(self):
        api = self._api((100, 100, 1200, 800), (0, 0, 1920, 1040), maximized=True, restore=(100, 100, 1200, 800))
        assert api._window_is_maximized() is False
        assert api._maximized is False
        assert api._restore_rect is None

    def test_a_resize_drag_never_flips_the_flag(self):
        api = self._api(
            (0, 0, 1920, 1040),
            (0, 0, 1920, 1040),
            maximized=False,
            resizing={"hwnd": 1},
        )
        assert api._window_is_maximized() is False


@pytest.mark.skipif(os.name != "nt", reason="Win32 window controls")
class TestMaximizeToggle:
    @staticmethod
    def _api(normal=(100, 100, 1200, 800)):
        api = main_web.Api.__new__(main_web.Api)
        api._maximized = False
        api._restore_rect = None
        api._resize = None
        api._window_hwnd = lambda: 1
        api._physical_window_rect = lambda hwnd: normal
        api._monitor_work_area = lambda hwnd: (0, 0, 1920, 1040)
        api._window_min_size = lambda hwnd: (960, 640)
        api._set_native_rounding = lambda hwnd, rounded: None
        api._live_window = lambda: None
        api.calls = []

        def set_rect(hwnd, rect):
            api.calls.append(tuple(rect))
            api._physical_window_rect = lambda h: tuple(rect)
            return True

        api._set_window_rect = set_rect
        return api

    def test_maximize_uses_the_work_area_and_restore_is_exact(self):
        api = self._api()
        first = api.window_toggle_maximize()
        assert first == {"ok": True, "maximized": True}
        assert api.calls[-1] == (0, 0, 1920, 1040)
        assert api._restore_rect == (100, 100, 1200, 800)

        second = api.window_toggle_maximize()
        assert second == {"ok": True, "maximized": False}
        assert api.calls[-1] == (100, 100, 1200, 800)
        assert api._restore_rect is None

    def test_a_window_with_no_saved_rect_restores_to_a_sensible_size(self):
        api = self._api(normal=(0, 0, 1920, 1040))
        result = api.window_toggle_maximize()
        assert result == {"ok": True, "maximized": False}
        x, y, width, height = api.calls[-1]
        assert (width, height) == (int(1920 * 0.86), int(1040 * 0.86))
        assert 0 <= x and 0 <= y


class TestChromeMarkup:
    @staticmethod
    def _chrome() -> str:
        html = _read("ui", "index.html")
        start = html.index('id="window-chrome"')
        return html[start:html.index("<!-- the eight resize edges", start)]

    def test_window_buttons_are_siblings_of_the_drag_strip(self):
        chrome = self._chrome()
        drag = chrome[chrome.index('class="titlebar-drag'):]
        drag = drag[:drag.index("</div>")]
        controls = chrome[chrome.index('class="window-controls"'):]
        assert "pywebview-drag-region" not in controls
        for button in ("win-min", "win-max", "win-close"):
            assert button not in drag, button
            assert f'id="{button}"' in controls, button

    def test_all_eight_resize_handles_exist(self):
        html = _read("ui", "index.html")
        assert html.count("data-window-resize=") == 8
        for edge in main_web.WINDOW_RESIZE_EDGES:
            assert f'data-window-resize="{edge}"' in html, edge


class TestChromeCss:
    @staticmethod
    def _block(css: str, selector: str) -> str:
        start = css.index(selector)
        return css[start:css.index("}", start)]

    def test_controls_never_drag_and_keep_a_36px_hit_target(self):
        css = _read("ui", "style.css")
        controls = self._block(css, ".window-controls {")
        assert "-webkit-app-region: no-drag" in controls
        assert "pointer-events: auto" in controls
        button = self._block(css, ".window-btn {")
        assert "min-width: 36px" in button
        assert "height: 28px" in button
        assert "cursor: pointer" in button

    def test_top_edge_and_corner_clear_the_close_button(self):
        css = _read("ui", "style.css")
        # The controls keep a 14px inset and the top edge stops 130px early, so
        # neither handle can sit on top of the Close glyph.
        assert "padding: 0 14px 0 0" in self._block(css, ".window-controls {")
        assert "right: 130px" in self._block(css, ".wr-top {")
        assert "width: 12px" in self._block(css, ".wr-top-left,")

    def test_maximized_flattens_the_frame_and_hides_the_handles(self):
        css = _read("ui", "style.css")
        assert "border-radius: 0" in self._block(css, "html.window-maximized .app,")
        assert "display: none" in self._block(css, "html.window-maximized .window-resize,")


class TestChromeWiring:
    def test_the_page_drives_the_resize_lifecycle(self):
        script = _read("ui", "app.js")
        chrome = script[script.index("function wireWindowChrome()"):]
        chrome = chrome[:chrome.index("\n/* ----", chrome.index("function wireWindowChrome()"))]
        for call in ("window_begin_resize", "window_resize_step", "window_resize_end"):
            assert call in chrome, call
        assert 'addEventListener("pointerdown"' in chrome
        assert "setPointerCapture" in chrome
        assert "requestAnimationFrame" in chrome
        assert 'addEventListener("dblclick"' in chrome
        assert "paintWindowMaximized" in chrome
        assert "window_maximized" not in chrome

    def test_maximized_class_is_toggled(self):
        script = _read("ui", "app.js")
        paint = script[script.index("function paintWindowMaximized("):]
        paint = paint[:paint.index("function wireWindowChrome()")]
        assert 'classList.toggle("window-maximized"' in paint

    def test_bridge_errors_are_logged_to_the_console(self):
        script = _read("ui", "app.js")
        bridge = script[script.index("async function callBridge("):]
        bridge = bridge[:bridge.index("/* ------------------------------------------------ frameless window chrome")]
        assert "console.error" in bridge

    def test_easy_drag_is_off_and_the_min_size_matches_the_clamp(self):
        source = _read("main_web.py")
        assert "easy_drag=False" in source
        assert "min_size=(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)" in source
        for name in (
            "window_minimize",
            "window_toggle_maximize",
            "window_close",
            "window_begin_resize",
            "window_resize_step",
            "window_resize_end",
        ):
            assert callable(getattr(main_web.Api, name)), name
