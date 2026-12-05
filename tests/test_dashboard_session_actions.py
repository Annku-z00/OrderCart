"""Dashboard WhatsApp card: reduced to its two survivors (the state chip and
the collecting target line + Manage-accounts link), per the seller's request.

The session list, the "+ New" pairing drawer, the per-row remove / QR / switch
buttons and the auto-reply bar were removed from the card: they live in
Settings → WhatsApp and the accounts panel.  These tests pin what SURVIVES
and what is deliberately gone, so a cosmetic rewrite cannot silently re-add
the card rows or drop the target line.
"""

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestDashboardSessionActions:
    @staticmethod
    def _files():
        with open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8") as fh:
            script = fh.read()
        with open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "ui", "style.css"), encoding="utf-8") as fh:
            css = fh.read()
        return html, script, css

    @staticmethod
    def _body(script, start_marker, end_marker):
        body = script[script.index(start_marker):]
        return body[:body.index(end_marker)]

    def test_the_card_keeps_only_the_target_line_and_manage_link(self):
        """The seller asked for the bottom target + Manage, then the chats."""
        html, script, css = self._files()
        assert 'id="wa-dash-hint"' in html
        assert 'id="btn-wa-dash-settings"' in html
        assert "Manage accounts →" in html
        assert 'id="wa-dash-state"' in html
        # The chats card: search box, list, and the chat view INSIDE the card
        # (no separate window: clicking a chat swaps the card's view).
        assert 'id="wa-chats-search"' in html
        assert 'id="wa-chats-list"' in html
        assert 'id="wa-dash-card"' in html
        assert 'id="wa-chat-view"' in html
        assert 'id="wa-chat-messages"' in html
        assert 'id="wa-chat-text"' in html
        assert 'id="btn-wa-chat-send"' in html
        assert 'id="btn-wa-chat-back"' in html
        # The old separate chat window is gone.
        assert 'id="wa-chat-panel"' not in html
        # The card's JS paints the state chip and the target hint only.
        card = self._body(script, "function renderWaDashCard(",
                          "/* Auto reply needs a real WhatsApp login")
        assert 'const dashHint = $("wa-dash-hint");' in card
        assert "Target: " in card
        # ...and nothing that rebuilds session rows.
        assert "wa-dash-row" not in card
        assert "switchWhatsApp" not in card
        assert "showAccountQr" not in card

    def test_the_chats_panel_wiring_exists(self):
        html, script, _css = self._files()
        assert "function wireWaChatsPanel(" in script
        assert "function loadWaChats(" in script
        assert "function openWaChat(" in script
        assert "function sendWaChatMessage(" in script
        assert "a.get_whatsapp_chats(" in script
        assert "a.get_whatsapp_chat_messages(" in script
        assert "a.send_whatsapp_message(" in script

    def test_the_chat_has_a_scroll_down_button_and_smooth_transitions(self):
        """The phone's round arrow + animated view switches."""
        html, script, css = self._files()
        assert 'id="btn-wa-scroll-down"' in html
        assert "function updateWaScrollDownButton(" in script
        assert 'behavior: "smooth"' in script
        assert "scroll-behavior: smooth;" in css
        assert "@keyframes wa-chat-in" in css
        assert "prefers-reduced-motion" in css

    def test_the_chat_opens_inside_the_card_not_a_window(self):
        """Clicking a chat swaps the card's view; there is no popup."""
        _html, script, _css = self._files()
        opened = self._body(script, "async function openWaChat(",
                            "async function loadWaChatMessages(")
        # The card gets the chat class and the view is shown in place.
        assert 'card.classList.add("is-chat")' in opened
        assert '$("wa-chat-view")' in opened
        assert "classList.remove(\"hidden\")" in opened
        # No floating panel geometry is computed any more.
        assert "getBoundingClientRect" not in opened
        assert "panel.style.width" not in opened
        closed = self._body(script, "function closeWaChatPanel(",
                            "function wireWaChatsPanel(")
        assert 'card.classList.remove("is-chat")' in closed
        assert '$("wa-chat-view")' in closed

    def test_the_removed_card_pieces_are_gone_from_the_page(self):
        html, script, _css = self._files()
        for element in ("wa-dash-list", "wa-dash-new-name", "btn-wa-dash-new",
                        "btn-wa-dash-link", "btn-wa-dash-ar",
                        "btn-wa-dash-refresh", "wa-dash-ar-text"):
            assert f'id="{element}"' not in html, element
        # The wiring that drove them is gone too.
        assert "function waDashDrawerOpen(" not in script
        assert "function onWaDashLinkPhone(" not in script
        assert "function onWaDashRefresh(" not in script
        assert "btn-wa-dash-new" not in script

    def test_the_auto_reply_bar_survives_only_as_a_status_no_op(self):
        """The old status painter stays but every element is guarded."""
        _html, script, _css = self._files()
        paint = self._body(script, "function paintWaDashAutoReplyButton(",
                           "/* The Dashboard's \"Collecting from\" strip")
        assert 'const btn = $("btn-wa-dash-ar");' in paint
        assert "if (!btn) return;" in paint

    def test_a_live_qr_frame_clears_the_waiting_message(self):
        """'Waiting…' under a perfectly good code looks like a dead button."""
        _html, script, _css = self._files()
        render = self._body(script, "function qrRender(", "async function refreshAccountQr(")
        assert 'if (src && state === "waiting_qr") $("qr-error").textContent = "";' in render

    def test_settings_keeps_the_fast_add_path(self):
        """Add must not depend on the account list arriving first."""
        _html, script, _css = self._files()
        settings = self._body(script, "async function onAddAccount(", "const TEST_IMAGE_BADGE")
        assert "accountIsLinked(added || { name: res.name, label: res.label })" in settings
