"""Regression tests for the remaining data-integrity audit findings."""
from __future__ import annotations

import copy
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import main_web
from auto_reply.brain import Decision
from auto_reply.service import AutoReplyService
from core.orchestrator import Orchestrator, ProcessResult, STATUS_FAILED, STATUS_OK
from frameflow_config import dump_round_trip, load_config


def _api(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    return main_web.Api()


def _fresh_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_corrupt_config_blocks_save_instead_of_overwriting_defaults(tmp_path, monkeypatch):
    cfg = _fresh_config(tmp_path, "whatsapp_api: [not closed\n")
    original = cfg.read_bytes()
    app = _api(tmp_path, monkeypatch)

    result = app.save_settings("http://127.0.0.1:9999", "", "Sales")

    assert result["ok"] is False
    assert "config.yaml" in str(result.get("error", ""))
    assert cfg.read_bytes() == original
    assert not (tmp_path / "config.yaml.bak").exists()


def test_saving_valid_config_rotates_a_backup_and_writes_new_value(tmp_path, monkeypatch):
    cfg = _fresh_config(
        tmp_path,
        "whatsapp_api:\n  base_url: http://old.example\n  session_name: Sales\n",
    )
    app = _api(tmp_path, monkeypatch)

    result = app.save_settings("http://new.example", "", "Sales")

    assert result["ok"] is True
    backup = tmp_path / "config.yaml.bak"
    assert backup.exists()
    assert "http://old.example" in backup.read_text(encoding="utf-8")
    assert load_config(str(cfg))["whatsapp_api"]["base_url"] == "http://new.example"


def test_dump_round_trip_is_atomic_and_refuses_a_corrupt_target(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("whatsapp_api:\n  session_name: old\n", encoding="utf-8")

    assert dump_round_trip(str(cfg), {"whatsapp_api": {"session_name": "new"}})
    assert load_config(str(cfg))["whatsapp_api"]["session_name"] == "new"
    assert (tmp_path / "config.yaml.bak").exists()

    cfg.write_text("whatsapp_api: [not closed\n", encoding="utf-8")
    original = cfg.read_bytes()
    assert not dump_round_trip(str(cfg), {"whatsapp_api": {"session_name": "newer"}})
    assert cfg.read_bytes() == original


def test_persist_failure_rolls_back_config_and_returns_ok_false(tmp_path, monkeypatch):
    app = _api(tmp_path, monkeypatch)
    before = copy.deepcopy(app.config)
    monkeypatch.setattr(app, "_persist_config", lambda **_: False)

    result = app.save_settings("http://changed.example", "", "Changed")

    assert result["ok"] is False
    assert "config.yaml" in str(result.get("error", ""))
    assert app.config == before


def test_persist_failure_rolls_back_whatsapp_accounts(tmp_path, monkeypatch):
    app = _api(tmp_path, monkeypatch)
    account = {
        "name": "Sales", "label": "Sales", "provider": "waha", "enabled": True,
    }
    assert app.save_whatsapp_accounts([account])["ok"] is True
    before = copy.deepcopy(app.config)
    monkeypatch.setattr(app, "_persist_config", lambda **_: False)

    result = app.save_whatsapp_accounts([{"name": "Other", "enabled": True}])

    assert result["ok"] is False
    assert app.config == before


def test_persist_failure_rolls_back_auto_reply_settings(tmp_path, monkeypatch):
    app = _api(tmp_path, monkeypatch)
    before = copy.deepcopy(app.config)
    monkeypatch.setattr(app, "_persist_config", lambda **_: False)

    result = app.save_auto_reply_settings({"enabled": True})

    assert result["ok"] is False
    assert "config.yaml" in str(result.get("error", ""))
    assert app.config == before


def test_persist_failure_rolls_back_the_collect_mode(tmp_path, monkeypatch):
    app = _api(tmp_path, monkeypatch)
    before = copy.deepcopy(app.config)
    monkeypatch.setattr(app, "_persist_config", lambda **_: False)

    result = app.set_collect_mode("all")

    assert result["ok"] is False
    assert "config.yaml" in str(result.get("error", ""))
    assert app.config == before


def test_delete_session_reports_failure_when_db_deletion_fails(tmp_path, monkeypatch):
    from whatsapp.neonize_client import NeonizeClient

    account = "Sales"
    cfg = {"whatsapp_api": {"accounts": [{"name": account, "enabled": True}]}}
    client = NeonizeClient.__new__(NeonizeClient)
    client.log = logging.getLogger("audit-test")
    client.config = copy.deepcopy(cfg)
    client.state_dir = str(tmp_path)
    client.session_name = account
    client.store = SimpleNamespace(delete_account=lambda name: True)
    client.session = SimpleNamespace(
        stop=lambda: None, logout=lambda: True, is_logged_in=lambda: True
    )
    monkeypatch.setattr(
        "whatsapp.neonize_client.drop_session_with_status",
        lambda name, state, log: (client.session, True),
    )
    monkeypatch.setattr(
        "whatsapp.neonize_client._remove_with_retry", lambda path, log: False
    )
    # A locked file is recoverable only when it can be journaled for the next
    # start; this test pins the genuinely hopeless case.
    monkeypatch.setattr(
        "whatsapp.neonize_client.queue_session_file_deletions",
        lambda state, paths, log: False,
    )

    result = client.delete_session_result(account)

    assert result["ok"] is False
    assert "could not delete" in str(result.get("error", "")).lower()
    assert "close OrderCart" in str(result.get("error", ""))
    assert client.config == cfg
    assert client.delete_session(account) is False


def test_delete_session_journals_a_windows_locked_db_for_next_start(
    tmp_path, monkeypatch
):
    from whatsapp.neonize_client import NeonizeClient

    account = "Sales"
    cfg = {"whatsapp_api": {"accounts": [{"name": account, "enabled": True}]}}
    client = NeonizeClient.__new__(NeonizeClient)
    client.log = logging.getLogger("audit-test")
    client.config = copy.deepcopy(cfg)
    client.state_dir = str(tmp_path)
    client.session_name = account
    client.store = SimpleNamespace(delete_account=lambda name: True)
    client.session = SimpleNamespace(
        stop=lambda: None, logout=lambda: True, is_logged_in=lambda: True
    )
    queued = []
    monkeypatch.setattr(
        "whatsapp.neonize_client.drop_session_with_status",
        lambda name, state, log: (client.session, True),
    )
    monkeypatch.setattr(
        "whatsapp.neonize_client._remove_with_retry", lambda path, log: False
    )
    monkeypatch.setattr(
        "whatsapp.neonize_client.queue_session_file_deletions",
        lambda state, paths, log: queued.extend(paths) or True,
    )

    result = client.delete_session_result(account)

    assert result["ok"] is True
    assert result["deferred_deletion"] is True
    assert "next time OrderCart starts" in result["warning"]
    assert len(queued) == 3                    # .db, -wal, -shm
    assert client.config["whatsapp_api"]["accounts"] == []


def test_delete_session_flags_offline_logout_failure(tmp_path, monkeypatch):
    from whatsapp.neonize_client import NeonizeClient

    account = "Sales"
    cfg = {"whatsapp_api": {"accounts": [{"name": account, "enabled": True}]}}
    client = NeonizeClient.__new__(NeonizeClient)
    client.log = logging.getLogger("audit-test")
    client.config = copy.deepcopy(cfg)
    client.state_dir = str(tmp_path)
    client.session_name = account
    client.store = SimpleNamespace(delete_account=lambda name: True)
    client.session = SimpleNamespace(
        stop=lambda: None, logout=lambda: False, is_logged_in=lambda: True
    )
    monkeypatch.setattr(
        "whatsapp.neonize_client.drop_session_with_status",
        lambda name, state, log: (client.session, False),
    )
    monkeypatch.setattr(
        "whatsapp.neonize_client._remove_with_retry", lambda path, log: True
    )

    result = client.delete_session_result(account)

    assert result["ok"] is True
    assert result["logout_failed"] is True
    assert client.config["whatsapp_api"]["accounts"] == []


class _RecordingSender:
    def __init__(self):
        self.sent = []

    def send_text(self, chat, text):
        self.sent.append(("text", chat, text))

    def send_image(self, chat, image, caption=""):
        self.sent.append(("image", chat, caption))


class _ImmediateSession:
    def add_message_listener(self, callback):
        pass

    def remove_message_listener(self, callback):
        pass


def test_stop_cancels_a_delayed_scheduled_send(monkeypatch):
    sender = _RecordingSender()
    service = AutoReplyService(
        "default", _ImmediateSession(), {}, sender=sender,
        sleep_func=lambda seconds: None,
    )
    service.settings.enabled = True
    service.start()
    gate = threading.Event()

    service._schedule(
        object(), "jid@s.whatsapp.net", Decision("ASK", text="hello"),
        delay=0.4,
    )
    service.stop()
    gate.wait(0.7)

    assert sender.sent == []
    assert service.pending == 0


def test_work_does_not_schedule_after_stop(monkeypatch):
    sender = _RecordingSender()
    service = AutoReplyService(
        "default", _ImmediateSession(), {}, sender=sender,
        sleep_func=lambda seconds: None,
    )
    service.settings.enabled = True
    service.start()
    service.stop()

    service._work(object(), "jid@s.whatsapp.net", "", False, object(), "")

    assert sender.sent == []
    assert service.pending == 0


class _FailingNotepad:
    mode = ""
    last_notice = ""
    last_notice_kind = ""

    def write_result(self, internal_id, extraction):
        raise OSError("disk full")

    def has_line(self, internal_id):
        return False

    def ensure_line(self, internal_id):
        pass


class _RecordingState:
    def __init__(self):
        self.marked = []

    def mark_processed(self, internal_id, data, timestamp=None):
        self.marked.append(internal_id)


class _NoopWriter:
    def write_result(self, internal_id, extraction):
        pass


def test_notepad_write_failure_does_not_mark_chat_processed(tmp_path):
    state = _RecordingState()
    orch = Orchestrator(
        api_client=object(), ocr_engine=object(), writer=_NoopWriter(),
        state=state, notepad_writer=_FailingNotepad(),
        log_callback=lambda message: None,
    )
    result = ProcessResult(1234, STATUS_OK, order_id="3420026566347011")

    returned = orch._persist(result, {"order_id": "3420026566347011"}, False)

    assert returned.status == STATUS_FAILED
    assert "notepad" in str(returned.error).lower()
    assert state.marked == []
