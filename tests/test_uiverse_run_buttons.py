"""
tests/test_uiverse_run_buttons.py
=================================

The dashboard's Run / Pause / Stop controls use the Uiverse.io button from
https://uiverse.io/levxyca/tidy-mayfly-7 (MIT, levxyca).  The source uses a
generic ``button`` selector, so this contract pins the scoped adaptation:
the three controls opt in with ``.uiverse-ctl``, the offset white shadow and
the press-down translation are kept, and no other button inherits the style.

Static checks only — there is no JS test runner in this repo.
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _read(name):
    with open(os.path.join(ROOT, "ui", name), encoding="utf-8") as fh:
        return fh.read()


def test_the_three_run_controls_opt_in():
    html = _read("index.html")
    group = html.split('<div class="run-group">', 1)[1].split("</div>", 1)[0]
    for button_id in ("btn-run", "btn-pause", "btn-stop"):
        assert 'id="' + button_id + '"' in group
        assert "uiverse-ctl" in group.split('id="' + button_id + '"')[0].split("<button")[-1]


def test_the_credit_is_at_the_top_of_the_added_css():
    css = _read("style.css")
    block = css.split("#view-dashboard .run-group .uiverse-ctl {", 1)[1]
    header = css[:css.index("#view-dashboard .run-group .uiverse-ctl {")]
    credit = "From Uiverse.io by levxyca - https://uiverse.io/levxyca/tidy-mayfly-7"
    assert credit in header
    assert "MIT License, Copyright (c) levxyca (Leticia 'levxyca')" in header
    assert block


def test_the_look_and_press_animation_are_kept():
    css = _read("style.css")
    rule = css.split("#view-dashboard .run-group .uiverse-ctl {", 1)[1].split("}", 1)[0]
    for declaration in (
        "color: #fafafa",
        "text-transform: uppercase",
        "border: 2px solid #fafafa",
        "border-radius: 10px",
        "background: #252525",
        "box-shadow: 3px 3px #fafafa",
    ):
        assert declaration in rule
    active = css.split(
        "#view-dashboard .run-group .uiverse-ctl:active:not(:disabled) {", 1
    )[1].split("}", 1)[0]
    assert "box-shadow: none" in active
    assert "transform: translate(3px, 3px)" in active


def test_the_style_cannot_leak_to_other_buttons():
    css = _read("style.css")
    # The source's unscoped selector is deliberately not present.
    assert "\nbutton {\n" not in css
    assert "#view-dashboard .run-group .uiverse-ctl" in css
    # Disabled buttons keep the dashboard's existing affordance.
    disabled = css.split(
        "#view-dashboard .run-group .uiverse-ctl:disabled {", 1
    )[1].split("}", 1)[0]
    assert "cursor: not-allowed" in disabled
