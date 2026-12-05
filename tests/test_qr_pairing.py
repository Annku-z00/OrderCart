"""The neonize QR pairing state machine and the QR modal's live polling UI.

Pins the ``waiting_qr -> pairing -> linked`` contract so a QR code never
silently expires and a scan is confirmed immediately.
"""

import os
import time

from whatsapp.neonize_client import NeonizeSession

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestQrRotation:
    def test_qr_event_enters_waiting_and_reports_a_live_frame(self, tmp_path):
        session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
        try:
            session._on_qr(None, b"https://wa.me/linked#aaa")
            assert session.qr_state == "waiting_qr"
            assert session.status == "SCAN_QR_CODE"
            assert session.last_qr == b"https://wa.me/linked#aaa"
            assert session.qr_frame_at is not None
            st = session.qr_status()
            assert st["state"] == "waiting_qr"
            assert st["seconds_left"] > 0
            assert st["qr_base64"]
            assert st["qr_base64"].startswith("data:image/png;base64,")
            assert st["error"] == ""
        finally:
            session.store.close()

    def test_a_rotated_frame_is_detectable(self, tmp_path):
        session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
        try:
            session._on_qr(None, b"https://wa.me/linked#aaa")
            first = session.last_qr_at
            time.sleep(0.02)
            session._on_qr(None, b"https://wa.me/linked#bbb")
            assert session.last_qr == b"https://wa.me/linked#bbb"
            assert session.qr_prev_frame_at is not None
            assert session.qr_frame_at > session.qr_prev_frame_at
            assert session.last_qr_at == session.qr_frame_at
            assert session.last_qr_at > first
        finally:
            session.store.close()

    def test_a_frame_expires_when_no_replacement_arrives(self, tmp_path):
        session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
        try:
            session._on_qr(None, b"https://wa.me/linked#aaa")
            session.qr_expires_in = 1
            session.last_qr_at = time.monotonic() - 5
            st = session.qr_status()
            assert st["state"] == "expired"
            assert st["seconds_left"] == 0
        finally:
            session.store.close()

    def test_pair_then_connected_moves_waiting_to_linked(self, tmp_path, monkeypatch):
        import whatsapp.neonize_client as neonize_client

        linked = []
        monkeypatch.setattr(neonize_client, "_fire_linked", linked.append)
        session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
        try:
            session._on_qr(None, b"https://wa.me/linked#aaa")
            assert session.qr_status()["state"] == "waiting_qr"
            session._on_pair_status(
                None, type("PairStatus", (), {"Status": 2, "Error": ""})()
            )
            assert session.qr_state == "pairing"
            assert linked == []
            session.status = "SCAN_QR_CODE"
            session._on_connected(None, None)
            assert session.qr_state == "linked"
            assert linked == ["gg"]
            assert session.qr_status()["state"] == "linked"
        finally:
            session.store.close()

    def test_reset_qr_clears_the_frame(self, tmp_path):
        session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
        try:
            session._on_qr(None, b"https://wa.me/linked#aaa")
            session.reset_qr()
            assert session.last_qr == b""
            assert session.qr_state == "idle"
            assert session.qr_frame_at is None
            assert session.qr_status()["state"] == "idle"
        finally:
            session.store.close()


class TestQrModalUi:
    def _files(self):
        with open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8") as fh:
            script = fh.read()
        with open(os.path.join(ROOT, "ui", "style.css"), encoding="utf-8") as fh:
            css = fh.read()
        return html, script, css

    def test_the_modal_has_live_pairing_controls(self):
        html, script, _css = self._files()
        # countdown + regenerate + pairing + success panels exist
        for element in ("qr-countdown", "btn-qr-regenerate", "qr-pairing",
                        "qr-success", "qr-linked-phone"):
            assert f'id="{element}"' in html, element
        # the live status is polled once a second, not on a fixed 2s image fetch
        assert "async function pollQrStatus(" in script
        assert "get_qr_status" in script
        assert "setInterval(() => pollQrStatus(name), 1000)" in script
        assert "function qrRender(" in script
        assert "QR refreshes in " in script
        assert "QR Scanned!" in html
        assert "Linked successfully!" in html
        assert "regenerate_qr" in script
        assert "function showToast(" in script
        # the backend exposes the live status endpoint
        assert "def get_qr_status(self, session" in open(
            os.path.join(ROOT, "main_web.py"), encoding="utf-8"
        ).read()

    def test_the_modal_never_serves_a_dead_code(self):
        _html, script, _css = self._files()
        # an expired frame dims the code and offers a fresh one
        assert "is-expired" in script
        assert "QR expired" in script
        assert "Generate New QR" in script
        # the forbidden "unknown error" placeholder is gone
        assert 'No QR code: " + (reason || "unknown error")' not in script

    def test_the_qr_overlay_is_global_not_inside_a_hidden_view(self):
        # The Dashboard's account pill / WhatsApp card open the same modal.
        # As a child of #view-settings (`.view.hidden { display: none }`) the
        # overlay was painted but never visible, with no error anywhere.
        from html.parser import HTMLParser

        class Ancestors(HTMLParser):
            VOID = {"img", "input", "br", "hr", "meta", "link"}

            def __init__(self):
                super().__init__()
                self.stack = []
                self.ancestors = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if attrs.get("id") == "qr-overlay":
                    self.ancestors = list(self.stack)
                if tag not in self.VOID:
                    self.stack.append((tag, attrs))

            def handle_endtag(self, tag):
                for i in range(len(self.stack) - 1, -1, -1):
                    if self.stack[i][0] == tag:
                        del self.stack[i:]
                        break

        html, _script, _css = self._files()
        parser = Ancestors()
        parser.feed(html)
        assert parser.ancestors, "qr-overlay not found in index.html"
        assert not any(
            {"view", "app"} & set((attrs.get("class") or "").split())
            for _tag, attrs in parser.ancestors
        ), "qr-overlay must live outside any hidden .view / clipped .app"

    def test_navigation_closes_the_qr_modal_and_its_poll(self):
        _html, script, _css = self._files()
        body = script[script.index("function switchView("):]
        body = body[:body.index("\n}") + 2]
        assert "closeAccountQr()" in body
