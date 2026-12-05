"""The dashboard's local font contract.

A packaged pywebview window is often offline, so a Google Fonts <link> is not
enough: the dashboard must ship DM Sans with the app.  The left workspace nav
keeps its own Inter stack, and the home dashboard heading keeps the Postmark
display face with DM Sans as its fallback.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "ui"


def _css() -> str:
    return (UI / "style.css").read_text(encoding="utf-8")


def _html() -> str:
    return (UI / "index.html").read_text(encoding="utf-8")


def test_dm_sans_is_bundled_with_the_ui():
    for name in (
        "DMSans-Variable-Latin.woff2",
        "DMSans-Variable-LatinExt.woff2",
        "OFL-DMSans.txt",
    ):
        path = UI / "fonts" / name
        assert path.is_file(), f"missing bundled font asset: {path}"
        assert path.stat().st_size > 0
    for name in (
        "DMSans-Variable-Latin.woff2",
        "DMSans-Variable-LatinExt.woff2",
    ):
        assert (UI / "fonts" / name).read_bytes()[:4] == b"wOF2"


def test_dm_sans_is_declared_locally_not_only_by_a_google_link():
    css = _css()
    html = _html()
    assert "font-family: 'DM Sans';" in css
    assert "DMSans-Variable-Latin.woff2" in css
    assert "DMSans-Variable-LatinExt.woff2" in css
    # The old network-only load is what made offline/packaged builds fall back.
    assert "fonts.googleapis.com/css2?family=DM+Sans" not in html


def test_the_whole_app_uses_dm_sans_and_the_nav_keeps_inter():
    css = _css()
    # One variable is the app-wide face; every view outside the rail inherits it.
    assert "--font-ui: 'DM Sans'" in css
    body = re.search(r"\nbody\s*\{[^}]*font-family[^}]*\}", css, re.S)
    assert body is not None
    assert "font-family: var(--font-ui)" in body.group(0)

    # The dashboard keeps its own alias so the scoped rules stay readable.
    assert "--font-dashboard: var(--font-ui)" in css
    assert "--dash-font: var(--font-dashboard)" in css
    assert "font-family: var(--dash-font)" in css

    nav = re.search(r"\.nav-panel\s*\{[^}]*\}", css, re.S)
    assert nav is not None
    assert "font-family: 'Inter'" in nav.group(0)


def test_home_dashboard_heading_uses_postmark_with_a_dm_sans_fallback():
    css = _css()
    display = re.search(r"--font-dashboard-display:\s*([^;]+);", css, re.S)
    assert display is not None
    stack = " ".join(display.group(1).split())
    assert stack.startswith("'Postmark Display Bold Style 2'")
    # No bundled Postmark asset exists, so the fallback must be the bundled
    # DM Sans - never a generic serif.
    assert "var(--font-ui)" in stack
    assert ", serif" not in stack
    assert "body:has(#view-dashboard:not(.hidden)) #page-title" in css
    assert "font-family: var(--font-dashboard-display)" in css


def _font_families_outside_face_blocks() -> list:
    """Every ``font-family`` value that is *not* an @font-face definition."""
    css = re.sub(r"@font-face\s*\{[^}]*\}", "", _css())
    return [" ".join(m.group(1).split())
            for m in re.finditer(r"font-family:\s*([^;}]+)", css)]


def test_no_rule_outside_the_rail_falls_back_to_another_face():
    """Every declared stack is DM Sans, mono, the rail, or the splash.

    This is the guard against a new rule quietly reintroducing a system or
    serif face on the dashboard, the Orders table or a form control.
    """
    allowed_prefixes = (
        "inherit",
        "var(--font-ui)",
        "var(--font-dashboard",
        "var(--dash-font)",
        "var(--dash-mono)",
        '"Cascadia Mono"',
        "Consolas",
        '"Font Awesome 6',
        "'Inter'",
        "'Cinzel'",          # the launch splash's editorial wordmark
    )
    offenders = [
        stack for stack in _font_families_outside_face_blocks()
        if not stack.startswith(allowed_prefixes)
    ]
    assert offenders == [], offenders

