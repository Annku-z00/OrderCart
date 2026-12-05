"""
tests/test_licence_device_copy.py
=================================

The **PC id is copyable** from every place the activation screen shows it.

Why this is pinned
------------------
A licence is bound to one machine, so the customer has to send the seller the id
of *their* PC - and the seller pastes that id into KeyMaker to bind the key.  The
id is a 17-character monospace string (``d_`` + 16 hex), and it used to sit in a
squeezed ``.lic-chip`` that carried ``overflow: hidden`` + ``text-overflow:
ellipsis``: on the activation overlay of a 1440 px window it rendered as
``d_20b4550`` / ``7300bcc45`` - wrapped mid-token, visually cut in two and with
**no way to copy it**.  A customer who retyped what they saw sent a broken id,
and a broken id cannot be licensed.

The fix, all of which this module pins:

* the chip is a real ``<button>`` (keyboard reachable, one click copies);
* the footer line that tells the customer to quote the id is a button too;
* the Settings card carries its own copy square next to the id;
* all three call the existing three-tier ``copyText()`` helper (browser
  clipboard -> ``execCommand`` -> the Python ``copy_to_clipboard`` bridge), so a
  build whose WebView2 refuses the async clipboard API still copies;
* the chip no longer ellipsises, so the whole id is visible;
* the copy controls are disabled until Python has answered once (there is no id
  to copy before that), and they copy the **stored** id rather than scraping the
  rendered text of a chip that may be showing an em dash.
"""

from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class TestTheMarkup:
    """The three places the id is shown are all controls, not plain text."""

    def _html(self) -> str:
        return _read("ui", "index.html")

    def _overlay(self) -> str:
        html = self._html()
        start = html.index('id="auth-overlay"')
        return html[start:html.index('<div class="app">')]

    def test_the_overlay_chip_is_a_copy_button(self):
        overlay = self._overlay()
        # One clickable pill, not the <span> that clipped the id.
        match = re.search(r"<button[^>]*id=\"lic-pcid\"", overlay)
        assert match, "the PC ID pill must be a <button> so it can be clicked"
        assert re.search(r"<span[^>]*id=\"lic-pcid\"", overlay) is None
        # It still carries the id itself, so a customer can read it too.
        assert 'id="lic-device"' in overlay

    def test_the_footer_prompt_is_a_copy_button(self):
        overlay = self._overlay()
        # The sentence "Contact the seller with this PC's id <id>" - the id in
        # it was a <code>, now it is a button in the same place.
        assert re.search(r"<code[^>]*id=\"lic-device-foot\"", overlay) is None
        assert re.search(r"<button[^>]*id=\"lic-device-foot\"", overlay)

    def test_the_settings_card_offers_a_copy_square(self):
        html = self._html()
        start = html.index('id="lic-set-device"')
        block = html[start:start + 700]
        assert 'id="btn-licence-copy-device"' in block

    def test_the_chip_shows_the_icon_and_the_id(self):
        overlay = self._overlay()
        block = overlay[overlay.index('id="lic-pcid"') - 300:]
        block = block[:block.index("</button>")]
        # The pill carries a copy glyph and a checkmark that the copied state
        # swaps in, plus the label it flips to.
        assert "lic-ic-copy" in block
        assert "lic-ic-check" in block
        assert 'id="lic-pcid-btn-label"' in block
        assert 'id="lic-device"' in block


class TestTheStyling:
    """The chip must stop ellipsising - that is what cut the id in half."""

    def _css(self) -> str:
        return _read("ui", "style.css")

    def test_the_copy_chip_never_ellipsises(self):
        css = self._css()
        block = css[css.index(".lic-chip.lic-copy {"):]
        block = block[:block.index("}")]
        assert "overflow: visible" in block
        assert "text-overflow: clip" in block
        # The shared chip keeps its ellipsis (the online chip is short), but the
        # id chip opts out above.
        assert ".lic-chip {" in css

    def test_all_three_copy_controls_have_hover_state(self):
        css = self._css()
        for selector in (
            ".lic-chip.lic-copy:hover",
            ".lic-foot-device:hover",
            ".lic-device-copy:hover",
        ):
            assert selector in css, selector + " has no hover state"


class TestTheWiring:
    """One helper, no scraping, and the existing clipboard fallback chain."""

    def _js(self) -> str:
        return _read("ui", "app.js")

    def test_the_helper_copies_the_stored_id(self):
        js = self._js()
        assert "function copyLicenceDevice()" in js
        helper = js[js.index("function copyLicenceDevice()"):]
        helper = helper[:helper.index("\n}")]
        # The id comes from the payload Python sent, never from the DOM text.
        assert "licenceDeviceId()" in helper
        assert "textContent" not in helper
        # And it goes through the shared three-tier copy helper.
        assert "copyText(" in helper

    def test_all_three_controls_are_wired(self):
        js = self._js()
        wiring = js[js.index("function wireLicence()"):]
        wiring = wiring[:wiring.index("\n}\n")]
        for element_id in (
            "lic-device-foot",
            "btn-licence-copy-device",
        ):
            assert '"' + element_id + '"' in wiring, element_id + " is not wired"

    def test_the_controls_stay_disabled_without_an_id(self):
        js = self._js()
        render = js[js.index("function renderLicence(state)"):]
        render = render[:render.index("\n}\n")]
        assert "lic-pcid" in render
        assert "btn-licence-copy-device" in render
        assert "disabled = !device" in render

    def test_an_empty_copy_is_reported_not_silent(self):
        js = self._js()
        helper = js[js.index("function copyLicenceDevice()"):]
        helper = helper[:helper.index("\n}")]
        # A click before the engine answered must explain itself.
        assert "appendLog(" in helper


class TestTheGate:
    """The activation screen must cover the app whenever it is *not* trusted.

    The overlay markup ships with ``hidden`` (a fast start must not flash it)
    and ``.app`` is only hidden by the sibling rule
    ``.auth-overlay:not(.hidden) ~ .app``.  So hiding the overlay on a trusted
    answer alone left the dashboard fully usable on an **untrusted** boot -
    revoked, expired or unverifiable - which is exactly how a revoked key kept
    "logging in".
    """

    def _js(self) -> str:
        return _read("ui", "app.js")

    def _render(self) -> str:
        js = self._js()
        body = js[js.index("function renderLicence(state)"):]
        return body[:body.index("\n}\n")]

    def test_the_overlay_ships_hidden(self):
        html = _read("ui", "index.html")
        start = html.index('id="auth-overlay"')
        tag = html[html.rindex("<", 0, start):start]
        assert "hidden" in tag, "the overlay must start hidden, not flash on boot"

    def _gate(self) -> str:
        """The last ``if (trusted)`` block - the one that drives the overlay.

        ``renderLicence`` has an earlier ``if (trusted)`` for the headline
        text, so anchoring on the first one tested the wrong statement.
        """
        render = self._render()
        return render[render.rindex("if (trusted)"):]

    def test_an_untrusted_answer_shows_the_overlay(self):
        gate = self._gate()
        assert "else" in gate
        assert "showLicenceOverlay()" in gate[gate.index("else"):]

    def test_a_trusted_answer_still_reveals_the_app(self):
        gate = self._gate()
        head = gate[:gate.index("else")]
        assert "hideLicenceOverlay()" in head
        assert "revealApp()" in head
class TestTheAccountSection:
    """The licence lives in the Account section, not in the sidebar.

    A standalone 🔑 sidebar entry meant two navigation systems for one idea,
    and the licence *is* account plumbing: the key is what makes the WhatsApp
    accounts usable.  It now sits in a second pane of the Settings view behind
    one flat tab row - the same card, the same ids, so ``renderLicence()`` and
    every existing test kept working.

    The nesting matters: ``#acct-pane-licence`` used to be *inside*
    ``#acct-pane-accounts``, and since a pane is hidden with ``.hidden``
    (``display: none !important``) a hidden parent would have hidden the
    licence tab's own content too - clicking *Licence* would have shown an
    empty page.  The pane must be a **sibling**.
    """

    def _html(self) -> str:
        return _read("ui", "index.html")

    def _js(self) -> str:
        return _read("ui", "app.js")

    def _element_block(self, html: str, marker: str) -> str:
        """The element opening at ``marker`` through its matching ``</div>``."""
        start = html.index(marker)
        start = html.rindex("<", 0, start)
        depth = 0
        pos = start
        while pos < len(html):
            next_open = html.find("<div", pos)
            next_close = html.find("</div>", pos)
            if next_close == -1:
                break
            if next_open != -1 and next_open < next_close:
                depth += 1
                pos = next_open + 4
                continue
            depth -= 1
            pos = next_close + 6
            if depth == 0:
                return html[start:pos]
        raise AssertionError("unbalanced <div> around " + marker)

    def test_the_licence_pane_is_a_sibling_not_a_child(self):
        accounts = self._element_block(self._html(), 'id="acct-pane-accounts"')
        assert "acct-pane-licence" not in accounts, (
            "the licence pane is nested inside the accounts pane - a hidden "
            "parent would blank the Licence tab"
        )
        assert "lic-set-name" not in accounts
        # ...and the licence pane really starts after the accounts pane closes.
        html = self._html()
        assert html.index('id="acct-pane-accounts"') < html.index('id="acct-pane-licence"')

    def test_the_tab_row_names_both_panes(self):
        html = self._html()
        tabs = self._element_block(html, 'id="acct-tabs"')
        for name in ("accounts", "licence"):
            assert 'data-acct-tab="' + name + '"' in tabs
            assert 'aria-controls="acct-pane-' + name + '"' in tabs
        # Exactly one tab may ship active, and it is the accounts one.
        assert tabs.count("acct-tab is-active") == 1
        assert 'id="acct-tab-accounts"' in tabs
        assert 'id="acct-tab-licence"' in tabs

    def test_the_licence_card_kept_every_id(self):
        pane = self._element_block(self._html(), 'id="acct-pane-licence"')
        for element_id in (
            "lic-set-name",
            "lic-set-plan",
            "lic-set-expiry",
            "lic-set-hint",
            "lic-set-device",
            "btn-licence-copy-device",
            "btn-licence-check",
            "licence-msg",
        ):
            assert 'id="' + element_id + '"' in pane, element_id + " left the licence card"

    def test_the_accounts_card_stays_in_its_own_pane(self):
        pane = self._element_block(self._html(), 'id="acct-pane-accounts"')
        for element_id in ("accounts-list", "btn-save-accounts", "btn-add-account"):
            assert 'id="' + element_id + '"' in pane, element_id + " moved out of the accounts pane"
        # The licence card must not have swallowed the account list.
        assert 'id="accounts-list"' not in self._element_block(
            self._html(), 'id="acct-pane-licence"'
        )

    def test_the_manage_row_carries_the_licence_chip(self):
        html = self._html()
        manage = self._element_block(html, 'id="wp-manage"')
        assert 'id="wp-licence-chip"' in manage
        # The chip rides inside the footer button, so no leftover sidebar row
        # may claim the licence is a destination of its own.
        assert 'data-goto="licence"' not in html

    def test_switch_account_tab_hides_the_other_pane(self):
        js = self._js()
        body = js[js.index("function switchAccountTab(name)"):]
        body = body[:body.index("\n}\n")]
        # Both dimensions have to move: the tab styling *and* the pane visibility.
        assert "data-acct-tab" in body
        assert 'classList.toggle("is-active"' in body
        assert 'setAttribute("aria-selected"' in body
        assert "data-acct-pane" in body
        assert 'classList.toggle("hidden"' in body

    def test_the_chip_opens_settings_on_the_licence_pane(self):
        js = self._js()
        wiring = js[js.index("function wireLicence()"):]
        wiring = wiring[:wiring.index("\n}\n")]
        assert "wp-licence-chip" in wiring
        chip = wiring[wiring.index("wp-licence-chip"):]
        chip = chip[:chip.index("});")]
        # The row's own click already goes to Settings - the chip must not
        # navigate twice, and it has to land on the licence pane.
        assert "stopPropagation()" in chip
        assert 'switchView("settings")' in chip
        assert 'switchAccountTab("licence")' in chip
        assert "wireAccountTabs()" in wiring

    def test_an_untrusted_state_opens_the_licence_pane(self):
        js = self._js()
        render = js[js.index("function renderLicence(state)"):]
        render = render[:render.index("\n}\n")]
        assert 'switchAccountTab("licence")' in render
        assert "wp-licence-chip" in render

