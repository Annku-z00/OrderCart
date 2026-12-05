"""
tests/test_boot_splash.py
=========================

The **boot splash**: the animated mark loops over the whole window until the
Python bridge is connected, then fades out and leaves the DOM.

What must hold:

* the loader is the **animated logo** inlined from ``ui/logo.svg`` - the swells
  drift, the cloud squishes, the sparkles twinkle, the brows lift and the
  eyelids blink, all in CSS/SVG (no clip to decode, no autoplay to refuse), so
  a slow or broken media stack can never hold the UI back;
* the open eyes are the real eyes: ``initBrandEyes()`` in ``app.js`` leans the
  pupils towards the cursor;
* the markup is decorative for screen readers;
* ``pywebviewReady`` lets the splash go, but a hard cap reveals the UI even
  when the bridge never connects (a dead bridge must never trap the seller);
* nothing is left behind afterwards: the element is removed from the DOM.
"""

from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class TestTheBuild:
    def test_the_build_bundles_the_ui_folder(self):
        spec = _read("OrderCart.spec")
        assert "('ui', 'ui')" in spec


class TestTheMarkup:
    def _html(self) -> str:
        return _read("ui", "index.html")

    def _block(self) -> str:
        html = self._html()
        start = html.index('id="boot-splash"')
        block = html[start:]
        return block[:block.index('<div class="app">')]

    def test_the_splash_sits_at_the_top_of_the_body(self):
        html = self._html()
        assert 'id="boot-splash"' in html
        # Before the app shell, so the first paint is the splash.
        assert html.index('id="boot-splash"') < html.index('<div class="app">')

    def test_the_loader_is_the_animated_mark(self):
        block = self._block()
        assert 'class="boot-logo"' in block
        # The two eyes the pupils are moved inside of.
        assert block.count('class="boot-pupil"') == 2
        # The reference artwork: the rounded-square clip and the two lids.
        assert 'id="boot-clip"' in block
        assert 'rx="48"' in block
        assert block.count('class="logo-lid"') == 2
        # Pure CSS/SVG: the old loading.mp4 clip is gone for good.
        assert "<video" not in block
        assert "loading.mp4" not in block

    def test_the_splash_is_decorative_for_screen_readers(self):
        block = self._block()
        assert 'aria-hidden="true"' in block
        assert "Starting OrderCart" in block


class TestTheAnimation:
    def _css(self) -> str:
        return _read("ui", "style.css")

    def test_every_part_of_the_mark_moves(self):
        css = self._css()
        for name in (
            "logo-float",
            "logo-shadow",
            "logo-drift",
            "logo-squish",
            "logo-twinkle",
            "logo-brow",
            "logo-blink",
        ):
            assert "@keyframes " + name in css, name

    def test_the_lids_run_on_the_blink_keyframes(self):
        css = self._css()
        block = css[css.index(".logo-lid {"):]
        block = block[:block.index("}")]
        assert "logo-blink" in block
        # Closed away at rest - the eyes are open on the first frame.
        assert "scaleY(0)" in block

    def test_the_mark_matches_the_reference_artwork(self):
        html = _read("ui", "index.html")
        block = html[html.index('id="boot-splash"'):]
        block = block[:block.index('<div class="app">')]
        # The reference draws the mark in a 240 x 262 box so the floor shadow
        # fits below the rounded square.
        assert 'viewBox="0 0 240 262"' in block
        assert 'class="logo-shadow"' in block
        # Both eyes keep the reference's asymmetric geometry.
        assert 'cx="95" cy="160" r="27"' in block
        assert 'cx="157" cy="153" r="29"' in block

    def test_the_mark_ignores_the_os_motion_flag(self):
        # Windows often ships with "Animation effects" off; Chromium then
        # reports prefers-reduced-motion: reduce.  The identity mark must keep
        # blinking/tracking there - only the quiet text pulse stands down.
        css = self._css()
        start = css.index("@media (prefers-reduced-motion: reduce)")
        block = css[start:start + 400]
        assert ".boot-text" in block
        assert "animation: none" in block
        for name in (".logo-lid", ".logo-float", ".logo-spark", ".brand-logo"):
            assert name not in block, name


class TestTheWiring:
    def _js(self) -> str:
        return _read("ui", "app.js")

    def test_the_splash_is_hidden_when_the_bridge_is_ready(self):
        js = self._js()
        assert "function hideBootSplash()" in js
        ready = js[js.index("function pywebviewReady()"):]
        assert "hideBootSplash();" in ready

    def test_a_hard_cap_always_reveals_the_ui(self):
        js = self._js()
        assert "BOOT_SPLASH_MAX_MS" in js
        assert "setTimeout(hideBootSplash, BOOT_SPLASH_MAX_MS)" in js
        # A short minimum keeps a fast start from flashing the splash.
        assert "BOOT_SPLASH_MIN_MS" in js

    def test_the_splash_pupils_follow_the_cursor(self):
        js = self._js()
        block = js[js.index("function initBrandEyes()"):]
        block = block[: block.index("\n/* ----")]
        assert ".boot-pupil" in block
        assert "pointermove" in block

    def test_nothing_is_left_behind_after_the_fade(self):
        js = self._js()
        assert 'splash.classList.add("boot-done")' in js
        assert "splash.remove()" in js

    def test_the_splash_sits_above_the_app(self):
        css = _read("ui", "style.css")
        block = css[css.index(".boot-splash {"):]
        block = block[:block.index("}")]
        assert "position: fixed" in block
        assert "inset: 0" in block
        assert "z-index: 9999" in block
