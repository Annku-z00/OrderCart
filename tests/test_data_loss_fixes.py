"""Regressions for the four verified data-loss findings (AUD-01/02/03/09).

These tests exercise the real writers, path helpers and bridge methods.  They
deliberately do not touch ``ocr/lens.py`` or any UI layout.
"""

from __future__ import annotations

import builtins
import os
from pathlib import Path

import pytest

from output.csv_writer import CSVWriter, _path_lock
from output.writer import NotepadWriter
from whatsapp.neonize_store import (
    migrate_legacy_neonize_dbs,
    neonize_db_path,
)


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


# -- AUD-01: collision-free session files -----------------------------------

def test_neonize_db_names_are_unique_for_colliding_account_names(tmp_path):
    one = neonize_db_path(str(tmp_path), "Sales")
    two = neonize_db_path(str(tmp_path), "sales")
    plus = neonize_db_path(str(tmp_path), "+919900000000")
    under = neonize_db_path(str(tmp_path), "_919900000000")
    assert len({_norm(p) for p in (one, two, plus, under)}) == 4


def test_legacy_session_migration_is_unambiguous_and_idempotent(tmp_path):
    state = tmp_path / "state"
    legacy_dir = state / "neonize"
    legacy_dir.mkdir(parents=True)
    legacy = legacy_dir / "Sales.db"
    legacy.write_bytes(b"legacy-session")

    migrate_legacy_neonize_dbs(str(state), [{"name": "Sales"}])

    target = Path(neonize_db_path(str(state), "Sales"))
    assert target.read_bytes() == b"legacy-session"
    assert not legacy.exists()

    # A second start-up must not clobber the already-migrated file.
    target.write_bytes(b"newer-session")
    migrate_legacy_neonize_dbs(str(state), ["Sales"])
    assert target.read_bytes() == b"newer-session"


def test_ambiguous_legacy_session_is_left_untouched(tmp_path):
    state = tmp_path / "state"
    legacy_dir = state / "neonize"
    legacy_dir.mkdir(parents=True)
    legacy = legacy_dir / "a_b.db"
    legacy.write_bytes(b"belongs-to-someone")

    migrate_legacy_neonize_dbs(str(state), ["a+b", "a_b"])

    assert legacy.read_bytes() == b"belongs-to-someone"
    assert not Path(neonize_db_path(str(state), "a+b")).exists()
    assert not Path(neonize_db_path(str(state), "a_b")).exists()


def test_api_startup_migrates_a_configured_legacy_session(tmp_path, monkeypatch):
    import main_web

    state = tmp_path / "state"
    legacy = state / "neonize" / "Sales.db"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy-session")
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    monkeypatch.setattr(
        main_web,
        "load_config",
        lambda _path: {"whatsapp_api": {"accounts": [{"name": "Sales"}]}},
    )

    main_web.Api()

    target = Path(neonize_db_path(str(state), "Sales"))
    assert target.read_bytes() == b"legacy-session"
    assert not legacy.exists()


def test_duplicate_account_names_are_rejected_before_any_session_is_created(
    tmp_path, monkeypatch
):
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    api.config["whatsapp_api"] = {
        "accounts": [{"name": "Sales", "label": "Sales", "enabled": True}],
    }
    result = api.add_whatsapp_account("sales")
    assert result["ok"] is False
    assert "already exists" in result["error"]


def test_saving_colliding_account_names_is_refused(tmp_path, monkeypatch):
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    result = api.save_whatsapp_accounts([
        {"name": "Sales", "enabled": True},
        {"name": "sales", "enabled": True},
    ])
    assert result["ok"] is False
    assert "unique" in result["error"]


# -- AUD-02: corrections cannot race the writer -----------------------------

def test_correction_is_refused_while_a_run_is_active(tmp_path, monkeypatch):
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    api._running.set()
    result = api.apply_correction("1", "123456789")
    assert result["ok"] is False
    assert "run is in progress" in result["error"]


def test_csv_writers_for_the_same_path_share_one_lock(tmp_path):
    path = str(tmp_path / "orders.csv")
    assert CSVWriter(path)._lock is CSVWriter(path)._lock
    assert CSVWriter(path)._lock is _path_lock(path)


# -- AUD-03: an unreadable live file is never replaced with empty content ----

def test_atomic_append_aborts_when_existing_file_cannot_be_read(
    tmp_path, monkeypatch
):
    path = tmp_path / "orders.txt"
    path.write_text("keep every row\n", encoding="utf-8")
    writer = NotepadWriter(str(path))
    real_open = builtins.open

    def guarded_open(file, mode="r", *args, **kwargs):
        if os.fspath(file) == str(path) and "r" in mode:
            raise OSError("simulated locked read")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    with pytest.raises(OSError):
        writer._atomic_append("12000,new\n")
    assert path.read_text(encoding="utf-8") == "keep every row\n"
    assert not Path(str(path) + ".tmp").exists()


# -- AUD-09: a locked output file is never truncated in place ----------------

def _raise_permission_error(*args, **kwargs):
    raise PermissionError("simulated Windows file lock")


def test_notepad_rewrite_leaves_original_intact_when_replace_fails(
    tmp_path, monkeypatch
):
    path = tmp_path / "orders.txt"
    path.write_text("original row\n", encoding="utf-8")
    writer = NotepadWriter(str(path))
    monkeypatch.setattr("output.writer.time.sleep", lambda *_: None)
    monkeypatch.setattr("output.writer.os.replace", _raise_permission_error)

    with pytest.raises(PermissionError):
        writer._rewrite(["replacement row"])
    assert path.read_text(encoding="utf-8") == "original row\n"
    assert Path(str(path) + ".tmp").exists()


def test_csv_rewrite_leaves_original_intact_when_replace_fails(
    tmp_path, monkeypatch
):
    path = tmp_path / "orders.csv"
    path.write_text("original csv\n", encoding="utf-8")
    writer = CSVWriter(str(path))
    monkeypatch.setattr("output.csv_writer.time.sleep", lambda *_: None)
    monkeypatch.setattr("output.csv_writer.os.replace", _raise_permission_error)

    with pytest.raises(PermissionError):
        writer._rewrite([{"internal_id": "1", "order_id": "replacement"}])
    assert path.read_text(encoding="utf-8") == "original csv\n"
    assert Path(str(path) + ".tmp").exists()
