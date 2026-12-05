"""
tests/test_web_speed_settings.py
================================

The Settings view exposes the two parallelism knobs
(``processing.chat_workers`` / ``processing.ocr_workers``).

  * ``get_settings`` reports them (clamped, never crashing on a bad value),
  * ``save_settings`` accepts 1..8, rejects zero / huge / non-numeric,
  * a blank value keeps the current one,
  * saving only the API fields never wipes them.

The bridge is a real :class:`main_web.Api` rooted in a temp folder, so the
write lands on a throwaway ``config.yaml``.
"""

from __future__ import annotations

import os

import pytest

import main_web
from frameflow_config import load_config
from ocr.engine import build_engine


def _make_api(tmp_path, monkeypatch):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    return main_web.Api()


class TestSpeedSettings:
    def test_get_settings_reports_the_worker_counts(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("processing", {})
        api.config["processing"]["chat_workers"] = 2
        api.config["processing"]["ocr_workers"] = 4

        payload = api.get_settings()

        assert payload["chat_workers"] == 2
        assert payload["ocr_workers"] == 4

    def test_get_settings_clamps_a_broken_value(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("processing", {})
        api.config["processing"]["chat_workers"] = "not-a-number"

        payload = api.get_settings()

        assert payload["chat_workers"] == 4

    def test_save_settings_persists_valid_workers(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)

        result = api.save_settings(
            "http://localhost:3001", "", "default",
            chat_workers=3, ocr_workers=2,
        )

        assert result["ok"] is True
        assert api.config["processing"]["chat_workers"] == 3
        assert api.config["processing"]["ocr_workers"] == 2
        saved = load_config(str(tmp_path / "config.yaml"))
        assert saved["processing"]["chat_workers"] == 3
        assert saved["processing"]["ocr_workers"] == 2

    @pytest.mark.parametrize("kwargs", [
        {"chat_workers": 0},
        {"chat_workers": 99},
        {"chat_workers": "many"},
        {"ocr_workers": 0},
        {"ocr_workers": 99},
        {"ocr_workers": "many"},
    ])
    def test_bad_worker_values_are_rejected(self, tmp_path, monkeypatch, kwargs):
        api = _make_api(tmp_path, monkeypatch)

        result = api.save_settings(
            "http://localhost:3001", "", "default", **kwargs
        )

        assert result["ok"] is False
        assert "must be" in (result.get("error") or "")

    def test_blank_worker_values_keep_the_current_ones(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("processing", {})
        api.config["processing"]["chat_workers"] = 2
        api.config["processing"]["ocr_workers"] = 4

        result = api.save_settings(
            "http://localhost:3001", "", "default",
            chat_workers="", ocr_workers=None,
        )

        assert result["ok"] is True
        assert api.config["processing"]["chat_workers"] == 2
        assert api.config["processing"]["ocr_workers"] == 4

    def test_saving_only_the_api_settings_does_not_wipe_workers(
        self, tmp_path, monkeypatch
    ):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("processing", {})
        api.config["processing"]["chat_workers"] = 5
        api.config["processing"]["ocr_workers"] = 6

        result = api.save_settings("http://localhost:3001", "", "default")

        assert result["ok"] is True
        assert api.config["processing"]["chat_workers"] == 5
        assert api.config["processing"]["ocr_workers"] == 6


class TestSkipLensOnEmptyLocalSetting:
    """The OCR toggle lives in Settings → Processing and saves to ``ocr.*``."""

    def test_get_settings_defaults_to_on(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)

        assert api.get_settings()["skip_lens_on_empty_local"] is True

    def test_get_settings_reports_a_disabled_value(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("ocr", {})["skip_lens_on_empty_local"] = False

        assert api.get_settings()["skip_lens_on_empty_local"] is False

    def test_get_settings_survives_a_broken_value(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("ocr", {})["skip_lens_on_empty_local"] = "maybe"

        assert api.get_settings()["skip_lens_on_empty_local"] is True

    def test_save_settings_persists_the_toggle_both_ways(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)

        result = api.save_settings(
            "http://localhost:3001", "", "default",
            skip_lens_on_empty_local="false",
        )
        assert result["ok"] is True
        assert api.config["ocr"]["skip_lens_on_empty_local"] is False
        saved = load_config(str(tmp_path / "config.yaml"))
        assert saved["ocr"]["skip_lens_on_empty_local"] is False
        assert api.get_settings()["skip_lens_on_empty_local"] is False

        result = api.save_settings(
            "http://localhost:3001", "", "default",
            skip_lens_on_empty_local=True,
        )
        assert result["ok"] is True
        assert api.config["ocr"]["skip_lens_on_empty_local"] is True
        saved = load_config(str(tmp_path / "config.yaml"))
        assert saved["ocr"]["skip_lens_on_empty_local"] is True

    def test_blank_value_keeps_the_current_setting(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("ocr", {})["skip_lens_on_empty_local"] = False

        result = api.save_settings(
            "http://localhost:3001", "", "default",
            skip_lens_on_empty_local="",
        )

        assert result["ok"] is True
        assert api.config["ocr"]["skip_lens_on_empty_local"] is False

    def test_saving_only_the_api_settings_does_not_flip_the_toggle(
        self, tmp_path, monkeypatch
    ):
        api = _make_api(tmp_path, monkeypatch)
        api.config.setdefault("ocr", {})["skip_lens_on_empty_local"] = False

        result = api.save_settings("http://localhost:3001", "", "default")

        assert result["ok"] is True
        assert api.config["ocr"]["skip_lens_on_empty_local"] is False


class TestSkipLensOnEmptyLocalUi:
    """The toggle is wired into Settings → Processing, not a hidden config key."""

    @staticmethod
    def _read(*parts):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "ui", *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_the_toggle_lives_in_the_processing_pane(self):
        html = self._read("index.html")
        pane = html[
            html.index('id="acct-pane-processing"'):
            html.index('id="acct-pane-autoreply"')
        ]

        assert 'id="set-skip-lens-empty"' in pane
        assert "Skip Lens on empty local OCR" in pane
        assert "pure non-English text without numbers" in pane

    def test_app_js_loads_and_saves_the_toggle(self):
        js = self._read("app.js")

        assert 'cfg.skip_lens_on_empty_local' in js
        assert '$("set-skip-lens-empty")' in js
        assert "collect, chatWorkers, ocrWorkers, skipLens" in js


def test_a_saved_toggle_reaches_the_engine_on_the_next_read(tmp_path, monkeypatch):
    """No restart: the saved file is the config the next run builds from."""
    api = _make_api(tmp_path, monkeypatch)
    assert api.save_settings(
        "http://localhost:3001", "", "default",
        skip_lens_on_empty_local=False,
    )["ok"] is True

    saved = load_config(str(tmp_path / "config.yaml"))
    assert build_engine(saved).skip_lens_on_empty_local is False
    assert api.get_settings()["skip_lens_on_empty_local"] is False
