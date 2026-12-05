"""A QR frame is only scannable while it is live.

The modal used to be handed a cached frame that WhatsApp had already rotated:
the backend treated any frame under 40 s as reusable, but neonize expires a
pairing code after 20 s.  The UI painted it with a fresh 20 s countdown, the
1-second status poll then flipped it to "QR expired", and a phone scan did
nothing.  These tests pin the backend hand-off and the countdown it reports.
"""

import os
import threading
import time

import main_web
import whatsapp.neonize_client as neonize

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Thread:
    def is_alive(self):
        return True


class _Store:
    def get_account(self, _name):
        return {}


class _Session:
    qr_expires_in = 20

    def __init__(self, payload, age):
        self.logged_in = threading.Event()
        self.status = "SCAN_QR_CODE"
        self.thread = _Thread()
        self.store = _Store()
        self.last_error = ""
        self.started = 0
        self.stopped = 0
        self.last_qr = payload
        self.last_qr_at = time.monotonic() - age
        self.qr_state = "waiting_qr" if age < self.qr_expires_in else "expired"

    def start(self):
        self.started += 1
        self.last_qr = b"fresh"
        self.last_qr_at = time.monotonic()
        self.qr_state = "waiting_qr"
        self.status = "SCAN_QR_CODE"

    def stop(self, timeout=5.0):
        self.stopped += 1


def _api(tmp_path, monkeypatch, session):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    api.config.setdefault("whatsapp_api", {})
    api.config["whatsapp_api"]["provider"] = "neonize"
    monkeypatch.setattr(neonize, "get_session", lambda *a, **k: session)
    monkeypatch.setattr(neonize, "set_linked_listener", lambda *_a, **_k: None)
    monkeypatch.setattr(
        neonize, "qr_png_data_url", lambda payload: "data:" + payload.decode()
    )
    return api


class TestQrHandoff:
    def test_an_expired_cached_frame_is_replaced_not_served(self, tmp_path, monkeypatch):
        session = _Session(b"stale", 25)
        api = _api(tmp_path, monkeypatch, session)

        result = api._neon_account_qr("gg")

        assert result["ok"] is True
        assert result["data_url"] == "data:fresh", result
        assert session.started == 1
        assert 0 < result["seconds_left"] <= session.qr_expires_in

    def test_a_live_frame_reports_its_remaining_seconds(self, tmp_path, monkeypatch):
        session = _Session(b"live", 5)
        api = _api(tmp_path, monkeypatch, session)

        result = api._neon_account_qr("gg")

        assert result["ok"] is True
        assert result["data_url"] == "data:live", result
        assert session.started == 0  # a live frame must not restart the session
        assert 10 <= result["seconds_left"] <= 20

    def test_the_modal_paints_the_backend_countdown(self):
        with open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8") as fh:
            script = fh.read()
        body = script[script.index("async function refreshAccountQr("):]
        body = body[:body.index("async function pollQrStatus(")]
        assert 'seconds_left: res.seconds_left' in body, (
            "the QR frame's remaining seconds must reach qrRender, otherwise "
            "the countdown lies about a stale frame"
        )
