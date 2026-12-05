"""
tests/test_config_bom.py
=========================

Regression guard for the "WAHA not reachable at http://localhost:3000 / 404"
failure.

A ``config.yaml`` saved by Notepad / many Windows editors starts with a UTF-8
BOM (bytes ``EF BB BF``).  Read with plain ``utf-8`` the BOM glues itself to
the first key (``"\\ufeffwhatsapp_api"``), so the whole ``whatsapp_api`` block
fails to merge and :func:`frameflow_config.load_config` silently falls back to
``DEFAULTS`` — base_url ``http://localhost:3000``, empty api_key, session
``default``.  The app then reports "WhatsApp API is not reachable ... 404".

:func:`frameflow_config.load_config` reads with ``utf-8-sig`` so the BOM is
dropped transparently.  These tests pin that behaviour.
"""

from __future__ import annotations

import frameflow_config


_BODY = (
    "whatsapp_api:\n"
    "  provider: waha\n"
    "  base_url: http://localhost:3001\n"
    "  api_key: ab0acbf620654eeb851f3f2bb8df1492\n"
    "  session_name: Jeetu\n"
    "  accounts:\n"
    "    - name: Jeetu\n"
    "      label: Jeetu\n"
    "      enabled: true\n"
)


def test_load_config_drops_leading_utf8_bom(tmp_path):
    """A BOM-prefixed file must still populate the ``whatsapp_api`` block."""
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(b"\xef\xbb\xbf" + _BODY.encode("utf-8"))

    loaded = frameflow_config.load_config(str(cfg))
    api = loaded["whatsapp_api"]

    assert api["base_url"] == "http://localhost:3001"
    assert api["api_key"] == "ab0acbf620654eeb851f3f2bb8df1492"
    assert api["session_name"] == "Jeetu"
    assert api["accounts"][0]["name"] == "Jeetu"


def test_load_config_without_bom_still_works(tmp_path):
    """The plain (no BOM) path is unaffected by the utf-8-sig change."""
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(_BODY.encode("utf-8"))

    loaded = frameflow_config.load_config(str(cfg))
    assert loaded["whatsapp_api"]["base_url"] == "http://localhost:3001"


def test_missing_whatsapp_block_falls_back_to_defaults(tmp_path):
    """A truly empty config keeps the documented default base_url."""
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(b"")

    loaded = frameflow_config.load_config(str(cfg))
    assert loaded["whatsapp_api"]["base_url"] == "http://localhost:3000"
