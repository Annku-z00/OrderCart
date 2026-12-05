"""
tests/test_guard_recovery.py
============================

The activation record must never lock a paying customer out after an update,
and the Licence screen must never say "valid" while the extraction runner says
"damaged".  This module pins the repair path and the shared verdict:

* a restored seal carries ``source="restored"`` so the *local* gate accepts its
  empty key (the published ledger never carries the plain key);
* a corrupted / schema-mismatched ``guard.bin`` is re-verified against the
  signed list on an online check before anyone is told to re-activate;
* a failed/interrupted save leaves the previous record byte-for-byte intact;
* ``Api.get_guard_state`` (the screen) and ``Api.guard_gate`` (RUN) read the
  same decorated verdict.

Everything is offline: GitHub is a fake fetcher over real signed bytes.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest

import main_web
from client_guard import store as guard_store_module
from client_guard.store import ENTROPY, GuardStore
from msguard import keyfmt, rsa, secretbox

from tests.test_msguard_licensing import (
    PC_A,
    Net,
    build_guard,
    make_row,
    make_text,
)


@pytest.fixture(scope="module")
def keys():
    private, public = rsa.new_keypair(2048)
    return private, public, rsa.public_to_pem(public)


@pytest.fixture()
def state_dir():
    folder = tempfile.mkdtemp(prefix="guard-recovery-")
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _key_and_net(private):
    key = keyfmt.new_key()
    return key, Net(make_text(private, [make_row(private, key, pc=PC_A)]))


def _record(store, pc=PC_A):
    return store.load()


class TestUiConsistency:
    def test_the_check_button_shows_the_same_reason_the_runner_logs(self):
        root = Path(__file__).resolve().parents[1]
        js = (root / "ui" / "app.js").read_text(encoding="utf-8")
        start = js.index("function onLicenceCheck()")
        block = js[start:start + 1100]
        assert "state.trusted" in block
        assert "state.reason" in block
        assert "textContent" in block
        assert "innerHTML" not in block


class TestRestoredSeal:
    def test_a_restored_seal_passes_the_local_gate(self, keys, state_dir):
        """The root cause of the 'valid UI / damaged RUN' mismatch."""
        private, _public, pem = keys
        _key, net = _key_and_net(private)

        online = build_guard(state_dir, pem, net=net).status(check_online=True)
        assert online["licensed"] is True
        assert online.get("restored") is True

        store = GuardStore(state_dir, PC_A)
        record = _record(store)
        assert record["source"] == "restored"
        assert record["key"] == ""

        # The runner never goes online.  An empty key is legitimate *only* for
        # a restored seal, which is what this marker says.
        local = build_guard(state_dir, pem, net=Net(ok=False)).status(check_online=False)
        assert local["licensed"] is True
        assert local["code"] == "ok"

    def test_ui_and_runner_agree_after_a_restore(self, keys, state_dir, tmp_path, monkeypatch):
        private, _public, pem = keys
        _key, net = _key_and_net(private)

        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
        guard = build_guard(state_dir, pem, net=net)
        monkeypatch.setattr(api, "_guard", guard)

        screen = api.get_guard_state(check_online=True)
        gate = api.guard_gate()

        assert screen["trusted"] is True
        assert "restored" in str(screen["reason"]).lower()
        assert gate == "", gate

    def test_a_restored_seal_survives_a_second_online_check(self, keys, state_dir):
        """An empty key must never be looked up like a typed key (not_listed)."""
        private, _public, pem = keys
        key, net = _key_and_net(private)
        first = build_guard(state_dir, pem, net=net).status(check_online=True)
        assert first["licensed"] is True
        assert GuardStore(state_dir, PC_A).load()["source"] == "restored"

        # The seller renews the row between checks.  The restored seal must
        # adopt the new row *and* its signed proof, or the local gate would
        # compare the new row against the old document and call it damaged.
        changed = Net(make_text(private, [make_row(private, key, days=90)]))
        second = build_guard(state_dir, pem, net=changed).status(check_online=True)
        assert second["licensed"] is True
        assert second["code"] == "ok"
        assert second.get("purged") is not True
        stored = GuardStore(state_dir, PC_A).load()
        assert stored["row"]["expiry"] != first["expiry"]
        assert make_row(private, key, days=90).expiry in stored["row"]["expiry"]
        assert stored["restore_document"] == changed.text

        local = build_guard(state_dir, pem, net=Net(ok=False)).status(
            check_online=False
        )
        assert local["licensed"] is True
        assert local["expiry"] == stored["row"]["expiry"]


class TestCorruptionRecovery:
    def test_a_torn_record_is_repaired_from_the_signed_list(self, keys, state_dir):
        private, _public, pem = keys
        key, net = _key_and_net(private)
        guard = build_guard(state_dir, pem, net=net)
        assert guard.activate(key)["licensed"] is True

        with open(os.path.join(state_dir, "guard.bin"), "wb") as handle:
            handle.write(b"half-written activation record")

        verdict = build_guard(state_dir, pem, net=net).status(check_online=True)
        assert verdict["licensed"] is True
        assert verdict.get("repaired") is True

        local = build_guard(state_dir, pem, net=Net(ok=False)).status(check_online=False)
        assert local["licensed"] is True

    def test_a_future_schema_is_migrated_not_called_damaged(self, keys, state_dir):
        private, _public, pem = keys
        key, net = _key_and_net(private)
        assert build_guard(state_dir, pem, net=net).activate(key)["licensed"] is True

        store = GuardStore(state_dir, PC_A)
        record = dict(store.load())
        record["v"] = 99                      # written by a newer build
        blob = secretbox.protect(
            json.dumps(record).encode("utf-8"),
            entropy=ENTROPY,
            machine_secret=PC_A.encode("utf-8"),
            prefer_dpapi=False,
        )
        with open(store.path, "wb") as handle:
            handle.write(blob)

        # A local-only read fails closed with an actionable message...
        offline = build_guard(state_dir, pem, net=Net(ok=False)).status(check_online=False)
        assert offline["licensed"] is False
        assert offline["code"] == "tampered"
        assert "Check again" in offline["reason"]

        # ...but an online check rebuilds the same licence from the signed list.
        repaired = build_guard(state_dir, pem, net=net).status(check_online=True)
        assert repaired["licensed"] is True
        assert repaired.get("repaired") is True
        assert GuardStore(state_dir, PC_A).load()["v"] == 1
        assert build_guard(state_dir, pem, net=Net(ok=False)).status(
            check_online=False
        )["licensed"] is True

    def test_an_older_normal_record_without_source_still_works_offline(
        self, keys, state_dir
    ):
        """Only provenance was added later; a valid key/row seal still works."""
        private, _public, pem = keys
        key, net = _key_and_net(private)
        assert build_guard(state_dir, pem, net=net).activate(key)["licensed"] is True

        store = GuardStore(state_dir, PC_A)
        record = dict(store.load())
        record.pop("source", None)
        assert store.save(record) is True

        local = build_guard(state_dir, pem, net=Net(ok=False)).status(
            check_online=False
        )
        assert local["licensed"] is True
        assert local["code"] == "ok"
        assert GuardStore(state_dir, PC_A).problem == ""

    def test_an_unrepairable_record_says_what_to_do(
        self, keys, state_dir, tmp_path, monkeypatch
    ):
        private, _public, pem = keys
        key, net = _key_and_net(private)
        assert build_guard(state_dir, pem, net=net).activate(key)["licensed"] is True
        with open(os.path.join(state_dir, "guard.bin"), "wb") as handle:
            handle.write(b"torn")

        offline = build_guard(state_dir, pem, net=Net(ok=False))
        verdict = offline.status(check_online=True)
        assert verdict["licensed"] is False
        assert verdict["code"] == "tampered"
        assert "Check again" in verdict["reason"]

        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
        monkeypatch.setattr(api, "_guard", offline)
        gate = api.guard_gate()
        assert "Check again" in gate
        local_state = api.get_guard_state(check_online=False)
        assert local_state["trusted"] is False
        assert "Check again" in str(local_state["reason"])


class TestAtomicSave:
    def test_an_interrupted_replace_keeps_the_previous_record(
        self, keys, state_dir, monkeypatch
    ):
        private, _public, pem = keys
        key, net = _key_and_net(private)
        assert build_guard(state_dir, pem, net=net).activate(key)["licensed"] is True

        store = GuardStore(state_dir, PC_A)
        before = open(store.path, "rb").read()

        def _fail_replace(_source, _target):
            raise OSError("simulated power cut")

        monkeypatch.setattr(guard_store_module.os, "replace", _fail_replace)
        assert store.update(last_seen="2099-01-01T00:00:00Z") is False
        assert open(store.path, "rb").read() == before
        assert not os.path.exists(store.path + ".tmp")

        monkeypatch.undo()
        status = build_guard(state_dir, pem, net=Net(ok=False)).status(
            check_online=False
        )
        assert status["licensed"] is True
        assert status["code"] == "ok"

    def test_a_save_flushes_before_replacing(self, state_dir, monkeypatch):
        """The temp file is fsynced before os.replace makes it visible."""
        calls = []
        real_replace = guard_store_module.os.replace

        def _replace(source, target):
            calls.append("replace")
            return real_replace(source, target)

        real_fsync = guard_store_module.os.fsync

        def _fsync(fd):
            calls.append("fsync")
            return real_fsync(fd)

        monkeypatch.setattr(guard_store_module.os, "replace", _replace)
        monkeypatch.setattr(guard_store_module.os, "fsync", _fsync)
        store = GuardStore(state_dir, PC_A)
        assert store.save({"v": 1, "key": "", "row": {}, "pc_id": PC_A}) is True
        assert calls == ["fsync", "replace"]
