"""Account removal must tear the session down cleanly on Windows.

A live neonize/Go client keeps its paired-device SQLite file open for the rest
of the process, and neonize exposes no "close store" call.  These tests pin the
two halves of the fix: stop the account's listeners first, and journal any file
Windows still blocks so the next start can unlink it before a client opens it.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import main_web  # noqa: E402
from whatsapp.neonize_store import (  # noqa: E402
    neonize_db_path,
    pending_deletions_path,
    queue_session_file_deletions,
)


def _api(tmp_path, monkeypatch):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    return main_web.Api()


def _accounts():
    return [
        {"name": "gg", "label": "Andro", "enabled": True},
        {"name": "default", "label": "Personal", "enabled": True},
    ]


def test_removing_an_account_stops_its_auto_reply_and_clears_its_mark(
    tmp_path, monkeypatch
):
    api = _api(tmp_path, monkeypatch)
    api.config["whatsapp_api"] = {
        "provider": "neonize",
        "accounts": _accounts(),
        "session_name": "gg",
    }
    api.config["auto_reply"] = {"enabled": True, "accounts": ["gg", "default"]}
    stopped = []
    api._auto_reply_services["gg"] = SimpleNamespace(stop=lambda: stopped.append("gg"))

    class FakeNeonize:
        def delete_session_result(self, name):
            return {"ok": True, "warning": "", "deferred_deletion": False}

        def close(self):
            pass

    monkeypatch.setattr(api, "_neon_client", lambda *a, **k: FakeNeonize())
    result = api.delete_whatsapp_account("gg")

    assert result["ok"] is True
    assert result["auto_reply_stopped"] is True
    assert stopped == ["gg"]
    assert api._auto_reply_services == {}
    assert api.config["auto_reply"]["accounts"] == ["default"]
    assert [a["name"] for a in api._configured_accounts()] == ["default"]


def test_a_failed_removal_reports_the_stopped_listener_without_losing_config(
    tmp_path, monkeypatch
):
    api = _api(tmp_path, monkeypatch)
    api.config["whatsapp_api"] = {
        "provider": "neonize",
        "accounts": _accounts(),
        "session_name": "gg",
    }
    api._auto_reply_services["gg"] = SimpleNamespace(stop=lambda: None)

    class FakeNeonize:
        def delete_session_result(self, name):
            return {"ok": False, "error": "database is locked"}

        def close(self):
            pass

    monkeypatch.setattr(api, "_neon_client", lambda *a, **k: FakeNeonize())
    result = api.delete_whatsapp_account("gg")

    assert result["ok"] is False
    assert result["auto_reply_stopped"] is True
    assert "database is locked" in result["error"]
    assert [a["name"] for a in api._configured_accounts()] == ["gg", "default"]


def test_startup_purges_a_deferred_session_database_before_any_client_opens_it(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    db = Path(neonize_db_path(str(state), "gg"))
    siblings = [Path(str(db) + suffix) for suffix in ("-wal", "-shm")]
    db.write_bytes(b"session")
    for sibling in siblings:
        sibling.write_bytes(b"journal")
    assert queue_session_file_deletions(
        str(state), [str(db)] + [str(p) for p in siblings]
    )

    api = _api(tmp_path, monkeypatch)

    assert api is not None
    assert not db.exists()
    assert all(not sibling.exists() for sibling in siblings)
    assert not Path(pending_deletions_path(str(state))).exists()


def test_the_cleanup_journal_never_touches_a_file_outside_the_session_folder(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    outside = tmp_path / "customer-notes.db"
    outside.write_bytes(b"keep me")
    journal = Path(pending_deletions_path(str(state)))
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps({"paths": [str(outside)]}), encoding="utf-8")

    _api(tmp_path, monkeypatch)

    assert outside.read_bytes() == b"keep me"


def test_a_session_cannot_be_recreated_while_its_files_are_being_removed(
    tmp_path,
):
    from whatsapp import neonize_client

    state = str(tmp_path / "state")
    neonize_client.drop_session_with_status("gg", state)
    try:
        with pytest.raises(RuntimeError, match="being removed"):
            neonize_client.get_session("gg", state)
    finally:
        neonize_client.finish_session_removal("gg", state)
    assert "gg" not in neonize_client._REMOVING


def test_a_journaled_session_file_cannot_be_reopened_before_the_next_start(
    tmp_path,
):
    from whatsapp import neonize_client

    state = str(tmp_path / "state")
    db = Path(neonize_db_path(state, "gg"))
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"stale credential")
    assert queue_session_file_deletions(state, [str(db)])

    with pytest.raises(RuntimeError, match="still being removed"):
        neonize_client.get_session("gg", state)


def test_the_ui_shows_a_deferred_removal_as_a_warning():
    app_js = Path(ROOT, "ui", "app.js").read_text(encoding="utf-8")
    css = Path(ROOT, "ui", "style.css").read_text(encoding="utf-8")
    assert "res.auto_reply_stopped" in app_js
    assert 'showAccountsMessage("✓ " + label + " removed — " + warning, "warn")' in app_js
    assert ".accounts-msg.is-warn" in css
    assert ".wa-dash-hint.is-warn" in css
