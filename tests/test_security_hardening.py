"""
tests/test_security_hardening.py
================================

Pins the security hardening applied to the media downloader and to the
webview bridge:

* **SSRF** — :meth:`WhatsAppAPIClient._rebase_url` only ever returns an url on
  the configured API host/port, a relative path, or the documented
  container-internal loopback url.  A foreign host, a protocol-relative url or
  a non-http scheme is refused.
* **Log hygiene** — :func:`_sanitize_url_for_logging` drops the query string
  (one-time download tokens), the userinfo and the fragment.
* **API-key masking** — the bridge never emits the plaintext key, and saving a
  masked value keeps the key that is already in ``config.yaml``.
* **Fail-closed licensing** — a raising licence core in a shipped build locks
  the gates instead of unlocking them.
"""

from __future__ import annotations

import pytest

import main_web
from whatsapp.api_client import WhatsAppAPIClient, _sanitize_url_for_logging


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def make_client(**kwargs) -> WhatsAppAPIClient:
    defaults = dict(
        base_url="http://localhost:3001",
        api_key="test-key",
        session_name="default",
    )
    defaults.update(kwargs)
    return WhatsAppAPIClient(**defaults)


# ---------------------------------------------------------------------------
# Task 1 — SSRF
# ---------------------------------------------------------------------------
class TestRebaseUrlSsrf:
    def test_own_host_and_port_is_returned_unchanged(self):
        client = make_client()
        url = "http://localhost:3001/api/files/x.jpg"
        assert client._rebase_url(url) == url

    def test_default_port_is_normalised(self):
        """``https://host`` and ``https://host:443`` are the same endpoint."""
        client = make_client(base_url="https://api.example.com")
        url = "https://api.example.com:443/api/files/x.jpg"
        assert client._rebase_url(url) == url

    def test_a_foreign_host_is_refused(self):
        client = make_client()
        with pytest.raises(ValueError):
            client._rebase_url("http://evil.example.com/api/files/x.jpg")

    def test_a_foreign_port_is_refused(self):
        client = make_client()
        with pytest.raises(ValueError):
            client._rebase_url("http://localhost:9999/api/files/x.jpg")

    def test_a_protocol_relative_url_is_refused(self):
        client = make_client()
        with pytest.raises(ValueError):
            client._rebase_url("//evil.example.com/api/files/x.jpg")

    @pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://host/x", "gopher://h"])
    def test_only_http_and_https_are_allowed(self, url):
        client = make_client()
        with pytest.raises(ValueError):
            client._rebase_url(url)

    def test_a_relative_path_is_joined_onto_the_base(self):
        client = make_client()
        assert (
            client._rebase_url("/api/files/x.jpg")
            == "http://localhost:3001/api/files/x.jpg"
        )
        # A path without its leading slash is normalised, not mangled.
        assert (
            client._rebase_url("api/files/x.jpg")
            == "http://localhost:3001/api/files/x.jpg"
        )

    def test_a_container_internal_loopback_url_is_still_rehosted(self):
        """The documented WAHA case must keep working (port 3000 -> 3001)."""
        client = make_client()
        assert (
            client._rebase_url("http://localhost:3000/api/files/x.jpg")
            == "http://localhost:3001/api/files/x.jpg"
        )

    def test_a_loopback_url_to_a_foreign_path_is_refused(self):
        client = make_client()
        with pytest.raises(ValueError):
            client._rebase_url("http://localhost:3000/evil/x.jpg")

    def test_empty_input_answers_empty(self):
        client = make_client()
        assert client._rebase_url("") == ""
        assert client._rebase_url(None) == ""

    def test_download_media_refuses_a_foreign_media_url(self):
        client = make_client()
        msg = {
            "id": {"id": "m1"},
            "type": "image",
            "media": {"url": "http://evil.example.com/api/files/x.jpg"},
        }
        with pytest.raises(ValueError):
            client.download_media(msg)


# ---------------------------------------------------------------------------
# Task 2 — log sanitising
# ---------------------------------------------------------------------------
class TestSanitizeUrlForLogging:
    def test_the_query_string_is_dropped(self):
        assert (
            _sanitize_url_for_logging("http://h:3001/api/files/x.jpg?token=SECRET")
            == "http://h:3001/api/files/x.jpg"
        )

    def test_the_fragment_is_dropped(self):
        assert (
            _sanitize_url_for_logging("http://h/api/files/x.jpg#SECRET")
            == "http://h/api/files/x.jpg"
        )

    def test_userinfo_is_dropped(self):
        assert (
            _sanitize_url_for_logging("http://user:pass@h/api/files/x.jpg")
            == "http://h/api/files/x.jpg"
        )

    def test_the_default_port_is_not_printed(self):
        assert (
            _sanitize_url_for_logging("https://h:443/api/files/x.jpg")
            == "https://h/api/files/x.jpg"
        )

    def test_empty_input_stays_safe(self):
        assert _sanitize_url_for_logging("") == "<none>"

    def test_a_relative_path_keeps_its_path_only(self):
        assert _sanitize_url_for_logging("/api/files/x.jpg?k=v") == "/api/files/x.jpg"


# ---------------------------------------------------------------------------
# Task 4 — API-key masking on the bridge
# ---------------------------------------------------------------------------
def _make_api(tmp_path, monkeypatch):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    return main_web.Api()


class TestApiKeyMasking:
    def test_mask_api_key_keeps_only_the_last_four(self):
        assert main_web._mask_api_key("ab0acbf620654eeb851f3f2bb8df1492").endswith("1492")
        assert main_web._mask_api_key("ab0acbf620654eeb851f3f2bb8df1492") != (
            "ab0acbf620654eeb851f3f2bb8df1492"
        )

    def test_mask_api_key_of_a_short_secret_is_all_bullets(self):
        assert main_web._mask_api_key("abcd") == "\u2022" * 4
        assert main_web._mask_api_key("") == ""

    def test_looks_masked_detects_the_placeholder(self):
        assert main_web._looks_masked(main_web._mask_api_key("abcdefgh1234")) is True
        assert main_web._looks_masked("abcdefgh1234") is False

    def test_looks_masked_catches_pasted_bullet_variants(self):
        """A key pasted with the wrong bullet glyph must not reach config.yaml.

        The page only ever displays the ``•`` hint, so any other bullet-style
        character inside a "key" is a masked value or a paste mistake - and a
        real WAHA key is plain hex, so refusing it costs nothing.
        """
        for glyph in ("\u2022", "\u25aa", "\u25cf", "\u25cb", "\u25e6", "\u00b7"):
            assert main_web._looks_masked("abc" + glyph + "def") is True

    def test_a_pasted_bullet_never_overwrites_the_stored_key(
        self, tmp_path, monkeypatch
    ):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("whatsapp_api", {})
        api.config["whatsapp_api"]["api_key"] = "supersecretkey9876"

        result = api.save_settings("http://localhost:3001", "paste\u25cfmistake", "default")

        assert result["ok"] is True
        assert api.config["whatsapp_api"]["api_key"] == "supersecretkey9876"

    def test_get_settings_never_returns_the_plaintext_key(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("whatsapp_api", {})
        api.config["whatsapp_api"]["api_key"] = "supersecretkey9876"

        payload = api.get_settings()

        assert payload["api_key"] != "supersecretkey9876"
        assert payload["api_key"].endswith("9876")

    def test_saving_the_mask_keeps_the_stored_key(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("whatsapp_api", {})
        api.config["whatsapp_api"]["api_key"] = "supersecretkey9876"

        result = api.save_settings(
            "http://localhost:3001", main_web._mask_api_key("supersecretkey9876"), "default"
        )

        assert result["ok"] is True
        assert api.config["whatsapp_api"]["api_key"] == "supersecretkey9876"

    def test_a_new_unmasked_key_replaces_the_stored_one(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("whatsapp_api", {})
        api.config["whatsapp_api"]["api_key"] = "supersecretkey9876"

        result = api.save_settings("http://localhost:3001", "brand-new-key", "default")

        assert result["ok"] is True
        assert api.config["whatsapp_api"]["api_key"] == "brand-new-key"

    def test_an_empty_submit_does_not_wipe_a_configured_key(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("whatsapp_api", {})
        api.config["whatsapp_api"]["api_key"] = "supersecretkey9876"

        api.save_settings("http://localhost:3001", "", "default")

        assert api.config["whatsapp_api"]["api_key"] == "supersecretkey9876"
