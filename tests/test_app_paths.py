"""The writable folder of a shipped build.

A portable copy must keep everything it writes inside its own ``data/`` folder
(``get_data_dir``), fall back to ``%LOCALAPPDATA%`` when the programme folder is
read-only, and never move an existing source checkout around.  The pre-``data``
layout (``logs/``, ``state/``, ``assets/``, ``orders.csv``, ``config.yaml``
beside the exe) is migrated once so an update never costs a customer their
resume history.
"""

from __future__ import annotations

import os

import pytest

import app_paths


@pytest.fixture(autouse=True)
def _clear_cache():
    app_paths.reset_cache()
    yield
    app_paths.reset_cache()


# ---------------------------------------------------------------------------
# app / data folder resolution
# ---------------------------------------------------------------------------
def test_source_run_keeps_the_project_folder(tmp_path):
    data = app_paths.get_data_dir(str(tmp_path), frozen=False)
    assert data == os.path.abspath(str(tmp_path))
    assert app_paths.data_dir_is_portable(str(tmp_path)) is True


def test_frozen_build_writes_into_a_data_subfolder(tmp_path):
    data = app_paths.get_data_dir(str(tmp_path), frozen=True)
    assert data == os.path.join(os.path.abspath(str(tmp_path)), "data")
    assert os.path.isdir(data)
    assert app_paths.data_dir_is_portable(str(tmp_path)) is True


def test_read_only_programme_folder_falls_back_to_local_appdata(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    # A *file* named data makes makedirs fail exactly like a read-only folder.
    (app / "data").write_text("not a folder", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    data = app_paths.get_data_dir(str(app), frozen=True)

    assert data == str(tmp_path / "local" / "OrderCart" / "data")
    assert os.path.isdir(data)
    assert app_paths.data_dir_is_portable(str(app), frozen=True) is False


def test_environment_override_wins(tmp_path, monkeypatch):
    monkeypatch.setenv(app_paths.DATA_DIR_ENV, str(tmp_path / "custom"))
    data = app_paths.get_data_dir(str(tmp_path / "app"), frozen=True)
    assert data == os.path.abspath(str(tmp_path / "custom"))


def test_the_answer_is_memoised(tmp_path):
    first = app_paths.get_data_dir(str(tmp_path), frozen=True)
    second = app_paths.get_data_dir(str(tmp_path), frozen=True)
    assert first == second
    app_paths.reset_cache()
    assert app_paths.get_data_dir(str(tmp_path), frozen=True) == first


def test_bundle_dir_prefers_the_unpacked_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(app_paths.sys, "_MEIPASS", str(tmp_path / "meipass"), raising=False)
    (tmp_path / "meipass").mkdir()
    assert app_paths.get_bundle_dir(str(tmp_path)) == str(tmp_path / "meipass")


def test_is_writable_dir_creates_the_folder(tmp_path):
    target = tmp_path / "nested" / "data"
    assert app_paths.is_writable_dir(str(target)) is True
    assert target.is_dir()


# ---------------------------------------------------------------------------
# legacy layout migration
# ---------------------------------------------------------------------------
def test_legacy_layout_is_moved_into_data(tmp_path):
    app = tmp_path / "app"
    (app / "logs").mkdir(parents=True)
    (app / "logs" / "ordercart.log").write_text("started", encoding="utf-8")
    (app / "state").mkdir()
    (app / "state" / "state.db").write_bytes(b"sqlite")
    (app / "assets").mkdir()
    (app / "assets" / "2361").mkdir()
    (app / "config.yaml").write_text("processing: {}\n", encoding="utf-8")
    (app / "orders.csv").write_text("1,OK\n", encoding="utf-8")

    data = app_paths.get_data_dir(str(app), frozen=True)
    moved = app_paths.migrate_legacy_layout(str(app), data)

    assert "logs/" in moved
    assert "state/" in moved
    assert "config.yaml" in moved
    assert "orders.csv" in moved
    assert (tmp_path / "app" / "data" / "logs" / "ordercart.log").is_file()
    assert (tmp_path / "app" / "data" / "state" / "state.db").read_bytes() == b"sqlite"
    assert (tmp_path / "app" / "data" / "config.yaml").read_text(encoding="utf-8") == "processing: {}\n"
    assert not (app / "logs").exists()
    assert not (app / "config.yaml").exists()


def test_migration_never_overwrites_a_newer_file(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "config.yaml").write_text("legacy\n", encoding="utf-8")
    data_dir = app / "data"
    data_dir.mkdir()
    (data_dir / "config.yaml").write_text("current\n", encoding="utf-8")

    moved = app_paths.migrate_legacy_layout(str(app), str(data_dir))

    assert "config.yaml" not in moved
    assert (data_dir / "config.yaml").read_text(encoding="utf-8") == "current\n"
    assert (app / "config.yaml").read_text(encoding="utf-8") == "legacy\n"


def test_migration_is_a_noop_for_a_source_checkout(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "a.log").write_text("x", encoding="utf-8")

    assert app_paths.migrate_legacy_layout(str(tmp_path)) == []
    assert (tmp_path / "logs" / "a.log").is_file()


def test_build_info_and_version_stay_beside_the_exe(tmp_path):
    """They describe the build, not the user - they must not move."""
    app = tmp_path / "app"
    app.mkdir()
    (app / "build_info.json").write_text("{}", encoding="utf-8")
    (app / "VERSION").write_text("2.3.0\n", encoding="utf-8")

    data = app_paths.get_data_dir(str(app), frozen=True)
    moved = app_paths.migrate_legacy_layout(str(app), data)

    assert "build_info.json" not in moved
    assert (app / "build_info.json").is_file()
    assert (app / "VERSION").is_file()
