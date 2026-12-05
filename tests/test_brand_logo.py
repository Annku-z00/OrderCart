"""
tests/test_brand_logo.py
========================

The **brand mark**: the rounded-square logo with the two eyes.

What must hold:

* ``ui/logo.svg`` is the design source of truth - a 200 x 200 rounded-square
  (rx 48) with exactly two pupils;
* ``ui/logo.png`` is the raster master rendered from it (square, transparent
  corners, so the taskbar icon keeps its rounded shape);
* ``ui/app.ico`` and ``app.ico`` are the built Windows icons, byte-identical;
* the identity card of the workspace nav in ``ui/index.html`` inlines the
  mark so ``initBrandEyes()`` in ``app.js`` can lean the pupils towards the
  cursor - bounded by the white of the eye.  The mark deliberately ignores
  ``prefers-reduced-motion`` (Windows often reports it with animation effects
  off, which used to leave the logo static).
"""

from __future__ import annotations

import os

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class TestTheVectorSource:
    def test_the_mark_is_a_rounded_square(self):
        svg = _read("ui", "logo.svg")
        assert 'viewBox="0 0 200 200"' in svg
        # The clip is what gives the mark its rounded-square silhouette.
        assert 'rx="48"' in svg
        assert "OrderCart" in svg

    def test_the_mark_has_two_eyes(self):
        svg = _read("ui", "logo.svg")
        assert svg.count('class="pupil"') == 2

    def test_the_icon_builder_reads_the_png_master(self):
        make = _read("make_icon.py")
        assert '"ui", "logo.png"' in make
        assert "app-icon-preview.png" in make

    def test_the_render_tool_points_at_the_svg(self):
        tool = _read("tools", "render_logo.py")
        assert '"ui" / "logo.svg"' in tool
        assert '"ui" / "logo.png"' in tool


class TestTheRasterMaster:
    def test_the_png_is_square_and_transparent_at_the_corners(self):
        path = os.path.join(ROOT, "ui", "logo.png")
        with Image.open(path) as image:
            image = image.convert("RGBA")
            width, height = image.size
            assert width == height and width >= 256
            # The rounded-square corners stay transparent - the icon must not
            # gain a square background.
            assert image.getpixel((0, 0))[3] == 0
            assert image.getpixel((width - 1, height - 1))[3] == 0
            # ... but the mark itself is painted.
            assert image.getpixel((width // 2, height // 2))[3] == 255


class TestTheArtifacts:
    def test_the_icons_were_built_from_the_same_master(self):
        ui_icon = os.path.join(ROOT, "ui", "app.ico")
        root_icon = os.path.join(ROOT, "app.ico")
        with open(ui_icon, "rb") as fh:
            ui_bytes = fh.read()
        with open(root_icon, "rb") as fh:
            root_bytes = fh.read()
        assert ui_bytes == root_bytes
        assert len(ui_bytes) > 10_000

    def test_the_window_icon_ships_with_the_ui(self):
        with open(os.path.join(ROOT, "main_web.py"), encoding="utf-8") as fh:
            entry = fh.read()
        assert 'icon=os.path.join(_ui_dir(), "app.ico")' in entry


class TestTheRailMark:
    def test_the_rail_inlines_the_mark(self):
        html = _read("ui", "index.html")
        assert 'class="brand-logo"' in html
        assert html.count('class="brand-pupil"') == 2
        assert 'aria-label="OrderCart"' in html
        # The raster copy is only the icon source now, not the rail image.
        assert "<img src=\"logo.png\"" not in html

    def test_the_eyes_follow_the_cursor(self):
        js = _read("ui", "app.js")
        assert "function initBrandEyes()" in js
        block = js[js.index("function initBrandEyes()"):]
        block = block[: block.index("\n/* ----")]
        assert "pointermove" in block
        # Travel is clamped to the white of the eye: one unit of clearance.
        assert 'getAttribute("r")' in block
        assert "- 1" in block
        # The tracking steers at pointer input, not autonomous motion, so it
        # stays on even when Windows reports prefers-reduced-motion: reduce
        # (that flag is what used to leave the pupils frozen on some PCs).
        assert "matchMedia" not in block

    def test_a_broken_mark_cannot_break_the_wiring(self):
        js = _read("ui", "app.js")
        assert "try { initBrandEyes(); } catch (err)" in js

    def test_the_mark_carries_the_shared_motion(self):
        html = _read("ui", "index.html")
        # Both inline copies (splash + workspace mark) animate the same parts:
        # the two sparkles per copy, the two lids per copy, the cloud, the
        # three swells and the two brows.
        assert html.count('class="logo-spark"') == 4
        assert html.count('class="logo-lid"') == 4
        assert html.count('class="logo-cloud"') == 2
        assert html.count('class="logo-wave') == 6
        assert html.count('class="logo-brow"') == 4

    def test_the_vector_source_animates_the_same_parts(self):
        svg = _read("ui", "logo.svg")
        assert "@keyframes logo-blink" in svg
        assert "@keyframes logo-drift" in svg
        assert 'class="logo-lid"' in svg
        assert 'class="logo-spark"' in svg
        # The static render still leaves the eyes open (lids closed away).
        assert "transform: scaleY(0)" in svg


class TestTheStyles:
    def test_the_rail_mark_keeps_its_box(self):
        css = _read("ui", "style.css")
        block = css[css.index(".brand-logo {"):]
        block = block[: block.index("}")]
        assert "width: 56px" in block
        assert "height: 56px" in block
