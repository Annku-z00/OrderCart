"""
tests/test_multi_account.py
===========================

Collecting orders from **several WhatsApp accounts** in one run.

* every account (every WAHA session) is scanned independently — an internal
  id that was already done for one account is still scanned for the next;
* the resume state is namespaced per account, so the accounts never block
  each other;
* the old single-column state table is migrated on the fly;
* the account manager lists the configured accounts next to the live WAHA
  sessions and persists which ones are ticked.
"""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import main_web
from state.state import StateStore

# ---------------------------------------------------------------------------
# The scoped resume state
# ---------------------------------------------------------------------------
class TestScopedState:
    def test_an_id_is_scanned_again_for_another_account(self, tmp_path):
        """Account A already did 12988 — account B still scans it."""
        path = str(tmp_path / "state.db")
        account_a = StateStore(path, scope="default")
        account_b = StateStore(path, scope="sales1")

        assert account_a.is_processed(12988) is False
        account_a.mark_processed(12988, {"type": "OK"})
        assert account_a.is_processed(12988) is True
        # The other account has its own slice of the state.
        assert account_b.is_processed(12988) is False

        account_b.mark_processed(12988, {"type": "OK"})
        assert account_b.is_processed(12988) is True
        assert account_a.is_processed(12988) is True

    def test_the_scope_is_listed(self, tmp_path):
        path = str(tmp_path / "state.db")
        StateStore(path, scope="default").mark_processed(1)
        StateStore(path, scope="sales1").mark_processed(2)
        store = StateStore(path)
        assert store.scopes() == ["default", "sales1"]

    def test_the_legacy_table_is_migrated(self, tmp_path):
        """An old state.db (no scope column) keeps its rows."""
        path = str(tmp_path / "state.db")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE processed (id INTEGER PRIMARY KEY, "
            "result_json TEXT, timestamp TEXT)"
        )
        conn.execute(
            "INSERT INTO processed (id, result_json, timestamp) VALUES (?, ?, ?)",
            (12988, '{"type": "OK"}', "2026-10-21 10:00:00"),
        )
        conn.commit()
        conn.close()

        store = StateStore(path)
        assert store.is_processed(12988) is True
        assert store.get_result(12988) == {"type": "OK"}
        # The rows moved into the default scope.
        assert store.scopes() == [""]


# ---------------------------------------------------------------------------
# The account manager
# ---------------------------------------------------------------------------
class TestAccountManager:
    def _api(self, tmp_path, monkeypatch, accounts=None):
        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        api.config.setdefault("whatsapp_api", {})
        # The account manager in these tests is the WAHA contract.
        api.config["whatsapp_api"]["provider"] = "waha"
        if accounts is not None:
            api.config["whatsapp_api"]["accounts"] = accounts
        return api

    def test_a_config_without_accounts_still_works(self, tmp_path, monkeypatch):
        """The old single-account config keeps working."""
        api = self._api(tmp_path, monkeypatch)
        api.config["whatsapp_api"].pop("accounts", None)
        api.config["whatsapp_api"]["session_name"] = "default"

        assert api._configured_accounts() == [
            {"name": "default", "label": "default", "enabled": True}
        ]
        assert len(api._enabled_accounts()) == 1

    def test_an_explicitly_empty_account_list_stays_empty(self, tmp_path, monkeypatch):
        """`accounts: []` means no session is left — not the legacy fallback.

        The list is live WAHA data: when every session was deleted there, the
        file must not resurrect the old ``session_name`` as a phantom account
        (a later Add would otherwise append to it).
        """
        api = self._api(tmp_path, monkeypatch, accounts=[])
        api.config["whatsapp_api"]["session_name"] = "Jeetu"

        assert api._configured_accounts() == []
        assert api._enabled_accounts() == []

    def test_the_ticked_accounts_are_used(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "default", "label": "Personal", "enabled": True},
            {"name": "sales1", "label": "Shop A", "enabled": False},
            {"name": "sales2", "label": "Shop B", "enabled": True},
        ])
        enabled = api._enabled_accounts()
        assert [a["name"] for a in enabled] == ["default", "sales2"]

    def test_the_run_says_which_accounts_it_visits(self, tmp_path, monkeypatch):
        """A seller with two phones needs to see which ones a run uses."""
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "gg", "label": "Andro", "enabled": True},
            {"name": "default", "label": "Personal", "enabled": True},
            {"name": "old", "label": "Old phone", "enabled": False},
        ])
        messages = []
        visits = []
        monkeypatch.setattr(api, "_emit_log", messages.append)
        monkeypatch.setattr(
            api, "_session_statuses",
            lambda required=None: {"gg": "WORKING", "default": "WORKING"},
        )
        monkeypatch.setattr(
            api, "_run_one_account",
            lambda account, *args: visits.append(account["name"]),
        )

        api._worker_main(1, 2, "orders.txt", "notepad", True)

        text = "\n".join(messages)
        assert visits == ["gg", "default"]
        assert "Collecting from 2 WhatsApp account(s)" in text
        assert "Andro (gg, WORKING)" in text
        assert "Personal (default, WORKING)" in text
        assert "Old phone" not in text          # unticked accounts stay out
        assert "═══ Andro  (gg, WORKING) ═══" in text
        assert "═══ Personal  (default, WORKING) ═══" in text

    def test_an_account_that_is_not_linked_is_reported_in_the_listing(
        self, tmp_path, monkeypatch
    ):
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "gg", "label": "Andro", "enabled": True},
            {"name": "default", "label": "Personal", "enabled": True},
        ])
        messages = []
        visits = []
        monkeypatch.setattr(api, "_emit_log", messages.append)
        monkeypatch.setattr(
            api, "_session_statuses",
            lambda required=None: {"gg": "WORKING", "default": "SCAN_QR_CODE"},
        )
        monkeypatch.setattr(
            api, "_run_one_account",
            lambda account, *args: visits.append(account["name"]),
        )

        api._worker_main(1, 2, "orders.txt", "notepad", True)

        text = "\n".join(messages)
        assert "Personal (default, SCAN_QR_CODE)" in text
        assert visits == ["gg"]                 # the unlinked one is skipped
        assert "is not linked yet" in text

    def test_saving_the_accounts_persists_them(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.save_whatsapp_accounts([
            {"name": "default", "label": "Personal", "enabled": True},
            {"name": "sales1", "label": "Shop A", "enabled": False},
        ])
        assert result["ok"] is True
        assert api.config["whatsapp_api"]["accounts"][1]["label"] == "Shop A"
        # The first ticked account becomes the default session.
        assert api.config["whatsapp_api"]["session_name"] == "default"

    def test_saving_accepts_a_json_string(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.save_whatsapp_accounts(
            '[{"name": "sales1", "label": "Shop A", "enabled": true}]'
        )
        assert result["ok"] is True
        assert api.config["whatsapp_api"]["accounts"][0]["name"] == "sales1"

    def test_an_empty_account_list_is_refused(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.save_whatsapp_accounts([])
        assert result["ok"] is False

    def test_removing_an_account_deletes_it_and_prunes_config(
        self, tmp_path, monkeypatch
    ):
        """Remove must delete the WhatsApp session, not just hide the row.

        The old Settings button spliced the array, so the next live read put
        the account back.  This pins the real path: the transport is asked to
        delete the session, the config loses the account, and a different
        account is left alone.
        """
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "gg", "label": "Andro", "enabled": True},
            {"name": "default", "label": "Personal", "enabled": True},
        ])
        api.config["whatsapp_api"]["provider"] = "neonize"

        removed = []

        class FakeNeonize:
            def delete_session(self, name):
                removed.append(name)
                return True

            def close(self):
                pass

        monkeypatch.setattr(api, "_neon_client", lambda *a, **k: FakeNeonize())
        result = api.delete_whatsapp_account("gg")

        assert result["ok"] is True
        assert removed == ["gg"]
        assert [a["name"] for a in api._configured_accounts()] == ["default"]
        assert api.config["whatsapp_api"]["session_name"] == "default"

    def test_removing_the_last_account_leaves_an_empty_list(
        self, tmp_path, monkeypatch
    ):
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "gg", "label": "Andro", "enabled": True},
        ])
        api.config["whatsapp_api"]["provider"] = "neonize"

        class FakeNeonize:
            def delete_session(self, name):
                return True

            def close(self):
                pass

        monkeypatch.setattr(api, "_neon_client", lambda *a, **k: FakeNeonize())
        result = api.delete_whatsapp_account("gg")

        assert result["ok"] is True
        assert api._configured_accounts() == []
        assert api.config["whatsapp_api"]["session_name"] == "default"

    def test_removing_an_account_is_refused_while_a_run_is_active(
        self, tmp_path, monkeypatch
    ):
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "gg", "label": "Andro", "enabled": True},
        ])
        api._running.set()
        try:
            result = api.delete_whatsapp_account("gg")
        finally:
            api._running.clear()
        assert result["ok"] is False
        assert "Stop the current run" in result["error"]

    def test_a_duplicate_account_is_dropped(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.save_whatsapp_accounts([
            {"name": "default", "label": "A", "enabled": True},
            {"name": "default", "label": "B", "enabled": True},
        ])
        assert result["ok"] is True
        assert len(result["accounts"]) == 1

    def test_the_list_merges_the_config_and_the_server(self, tmp_path, monkeypatch):
        """A session the server knows but the config does not is offered."""
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "default", "label": "Personal", "enabled": True},
        ])

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions(self, retries=None):
                return [
                    {"name": "default", "status": "WORKING", "me": "Andro"},
                    {"name": "sales1", "status": "SCAN_QR_CODE", "me": ""},
                ]

            def list_sessions_checked(self, retries=None):
                return True, self.list_sessions(retries)

            def get_session(self, name):
                return next(
                    (s for s in self.list_sessions() if s["name"] == name), None
                )

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)

        info = api.get_whatsapp_accounts()
        names = [a["name"] for a in info["accounts"]]
        assert "default" in names
        assert "sales1" in names

        by_name = {a["name"]: a for a in info["accounts"]}
        assert by_name["default"]["status"] == "WORKING"
        assert by_name["default"]["enabled"] is True
        # A server session the config does not list is not ticked yet.
        assert by_name["sales1"]["enabled"] is False
        # The server answered: everything it lists is live.
        assert info["server_ok"] is True
        assert by_name["default"]["live"] is True
        assert by_name["sales1"]["live"] is True

    def test_an_account_deleted_in_waha_leaves_the_list(self, tmp_path, monkeypatch):
        """`Jeetu1` was deleted in WAHA — it must vanish, not linger as a row.

        The WAHA session list is the source of truth: an account config.yaml
        still carries but the server no longer lists is dropped from the
        answer **and** from the file, so the account manager stays live data.
        """
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "gg", "label": "Andro", "enabled": False},
            {"name": "Jeetu", "label": "Jeetu", "enabled": True},
            {"name": "Jeetu1", "label": "Jeetu1", "enabled": False},
        ])
        api.config["whatsapp_api"]["session_name"] = "Jeetu"

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions_checked(self, retries=None):
                return True, [
                    {"name": "gg", "status": "WORKING", "me": "Andro"},
                    {"name": "Jeetu", "status": "WORKING", "me": "customize"},
                ]

            def get_session(self, name):
                return None          # Jeetu1 is really gone (404)

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)
        persisted = {}
        monkeypatch.setattr(
            api, "_persist_config", lambda **fields: persisted.update(fields)
        )
        messages: list = []
        monkeypatch.setattr(api, "_emit_log", messages.append)

        info = api.get_whatsapp_accounts()

        # The page is handed the live list only — no phantom Jeetu1 row.
        assert [a["name"] for a in info["accounts"]] == ["gg", "Jeetu"]
        assert all(a["live"] is True for a in info["accounts"])

        # config.yaml was pruned in the same breath, so the deleted session
        # cannot come back the next time the engine is offline.
        assert [a["name"] for a in api.config["whatsapp_api"]["accounts"]] == [
            "gg", "Jeetu",
        ]
        assert [a["name"] for a in persisted["accounts"]] == ["gg", "Jeetu"]
        assert persisted["session_name"] == "Jeetu"
        assert "Jeetu1" in "\n".join(messages)
        assert "no longer exist in WhatsApp" in "\n".join(messages)

    def test_the_last_account_deleted_in_waha_empties_the_config(
        self, tmp_path, monkeypatch
    ):
        """Deleting every session in WAHA must leave an empty list, not a ghost."""
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "Jeetu", "label": "Jeetu", "enabled": True},
        ])
        api.config["whatsapp_api"]["session_name"] = "Jeetu"

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions_checked(self, retries=None):
                return True, []

            def get_session(self, name):
                return None          # every session is really gone (404)

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)
        persisted = {}
        monkeypatch.setattr(
            api, "_persist_config", lambda **fields: persisted.update(fields)
        )

        info = api.get_whatsapp_accounts()

        assert info["server_ok"] is True
        assert info["accounts"] == []
        assert api.config["whatsapp_api"]["accounts"] == []
        assert persisted["accounts"] == []
        # The explicit empty list is authoritative: no phantom fallback.
        assert api._configured_accounts() == []

    def test_a_config_without_an_accounts_list_is_not_rewritten(
        self, tmp_path, monkeypatch
    ):
        """The single-account fallback has nothing in the file to prune."""
        api = self._api(tmp_path, monkeypatch)
        api.config["whatsapp_api"].pop("accounts", None)
        api.config["whatsapp_api"]["session_name"] = "default"

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions_checked(self, retries=None):
                return True, [{"name": "gg", "status": "WORKING", "me": ""}]

            def get_session(self, name):
                return None          # the configured fallback "default" is gone

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)
        persisted = []
        monkeypatch.setattr(
            api, "_persist_config", lambda **fields: persisted.append(fields)
        )

        info = api.get_whatsapp_accounts()

        # "default" is not on the server, so the fallback is not shown ...
        assert [a["name"] for a in info["accounts"]] == ["gg"]
        # ... but a config with no accounts list is left alone.
        assert persisted == []
        assert "accounts" not in api.config["whatsapp_api"]

    def test_an_offline_server_makes_nothing_stale(self, tmp_path, monkeypatch):
        """A closed Docker Desktop says *nothing* about the accounts.

        ``server_ok`` is False, so the page keeps showing the configured list
        instead of hiding every account or calling them deleted.
        """
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "Jeetu", "label": "Jeetu", "enabled": True},
        ])

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions_checked(self, retries=None):
                return False, []

            def get_session(self, name):
                raise AssertionError(
                    "an offline server must not be probed per session"
                )

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)
        persisted = []
        monkeypatch.setattr(
            api, "_persist_config", lambda **fields: persisted.append(fields)
        )

        info = api.get_whatsapp_accounts()
        assert info["server_ok"] is False
        assert [a["name"] for a in info["accounts"]] == ["Jeetu"]
        assert info["accounts"][0]["live"] is False
        # An outage must never edit config.yaml.
        assert persisted == []
        assert [a["name"] for a in api.config["whatsapp_api"]["accounts"]] == [
            "Jeetu",
        ]

    def test_a_session_missing_from_one_answer_is_confirmed_not_deleted(
        self, tmp_path, monkeypatch
    ):
        """One /api/sessions answer can miss a restarting session (Jeetu).

        The per-session endpoint still knows it, so the account must stay in
        the list, keep its tick and stay in config.yaml — pruning it here
        would delete the seller's only account while it is merely restarting.
        """
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "Jeetu", "label": "Jeetu", "enabled": True},
        ])

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions_checked(self, retries=None):
                return True, [{"name": "gg", "status": "WORKING", "me": ""}]

            def get_session(self, name):
                assert name == "Jeetu"
                return {"name": "Jeetu", "status": "STARTING", "me": "customize"}

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)
        persisted = []
        monkeypatch.setattr(
            api, "_persist_config", lambda **fields: persisted.append(fields)
        )

        info = api.get_whatsapp_accounts()
        by_name = {a["name"]: a for a in info["accounts"]}

        assert set(by_name) == {"gg", "Jeetu"}
        assert by_name["Jeetu"]["live"] is True
        assert by_name["Jeetu"]["status"] == "STARTING"
        assert persisted == []
        assert [a["name"] for a in api.config["whatsapp_api"]["accounts"]] == [
            "Jeetu",
        ]

    def test_a_session_that_cannot_be_confirmed_is_kept_as_unknown(
        self, tmp_path, monkeypatch
    ):
        """When the single-session check fails, nothing is known — so no prune."""
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "gg", "label": "Andro", "enabled": False},
            {"name": "Jeetu", "label": "Jeetu", "enabled": True},
        ])

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions_checked(self, retries=None):
                return True, [{"name": "gg", "status": "WORKING", "me": "Andro"}]

            def get_session(self, name):
                from whatsapp.api_client import WhatsAppAPIError

                raise WhatsAppAPIError("timeout asking for Jeetu")

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)
        persisted = []
        monkeypatch.setattr(
            api, "_persist_config", lambda **fields: persisted.append(fields)
        )

        info = api.get_whatsapp_accounts()
        by_name = {a["name"]: a for a in info["accounts"]}

        assert set(by_name) == {"gg", "Jeetu"}
        assert by_name["Jeetu"]["unknown"] is True
        assert by_name["Jeetu"]["live"] is False
        assert persisted == []

    def test_a_restarting_session_is_confirmed_for_the_run(
        self, tmp_path, monkeypatch
    ):
        """The run must not skip its only account because one list answer missed it."""
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "Jeetu", "label": "Jeetu", "enabled": True},
        ])

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions(self, retries=None):
                return [{"name": "gg", "status": "WORKING", "me": ""}]

            def get_session(self, name):
                return {"name": "Jeetu", "status": "STARTING", "me": "customize"}

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)

        statuses = api._session_statuses(required=["Jeetu"])

        assert statuses["gg"] == "WORKING"
        assert statuses["Jeetu"] == "STARTING"

    def test_the_qr_button_never_restarts_a_linked_session(
        self, tmp_path, monkeypatch
    ):
        """A linked account has no QR: say so and leave the session running.

        The old code restarted it on the 422, which interrupted WhatsApp and
        briefly dropped the session from /api/sessions (the run then skipped
        the seller's only account).
        """
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "Jeetu", "label": "Jeetu", "enabled": True},
        ])
        restarts = []

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            @classmethod
            def from_config(cls, config, session_name=None):
                return cls()

            def list_sessions(self, retries=None):
                return [{"name": "Jeetu", "status": "WORKING", "me": "customize"}]

            def restart_session(self, name):
                restarts.append(name)
                return True

            def _request(self, method, path, **kwargs):
                raise AssertionError("a linked session has no QR code to poll")

            def close(self):
                pass

        import whatsapp.api_client as api_client

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", FakeClient)

        result = api.get_account_qr("Jeetu")

        assert result["ok"] is False
        assert "linked already" in result["error"]
        assert restarts == []

    def test_a_neonize_qr_exception_is_reported_verbatim(
        self, tmp_path, monkeypatch
    ):
        """The modal must show the real database/transport error, not "unknown"."""
        api = self._api(tmp_path, monkeypatch, accounts=[
            {"name": "hello", "label": "Hello", "enabled": True},
        ])
        api.config["whatsapp_api"]["provider"] = "neonize"

        def boom(_name):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(api, "_neon_account_qr", boom)

        result = api.get_account_qr("hello")

        assert result["ok"] is False
        assert result["status"] == "ERROR"
        assert "RuntimeError: database is locked" in result["error"]


# ---------------------------------------------------------------------------
# The run itself visits every account
# ---------------------------------------------------------------------------
class TestRunOverSeveralAccounts:
    def _api(self, tmp_path, monkeypatch, accounts):
        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        api.config.setdefault("whatsapp_api", {})
        api.config["whatsapp_api"]["accounts"] = accounts
        return api

    def test_every_ticked_account_is_scanned(self, tmp_path, monkeypatch):
        """The worker walks the ticked accounts, one run each."""
        api = self._api(tmp_path, monkeypatch, [
            {"name": "default", "label": "Personal", "enabled": True},
            {"name": "sales1", "label": "Shop A", "enabled": True},
            {"name": "sales2", "label": "Shop B", "enabled": False},
        ])
        monkeypatch.setattr(
            api, "_session_statuses",
            lambda required=None: {"default": "WORKING", "sales1": "WORKING"},
        )

        visited = []

        def fake_run_one(account, start, end, output, output_format, dry_run, reprocess):
            visited.append(account["name"])

        monkeypatch.setattr(api, "_run_one_account", fake_run_one)
        api._worker_main(12988, 12990, "orders.csv", "csv", True, False)

        assert visited == ["default", "sales1"]

    def test_an_account_that_is_not_linked_is_skipped(self, tmp_path, monkeypatch):
        """An account that still waits for its QR scan must not fail the run."""
        api = self._api(tmp_path, monkeypatch, [
            {"name": "default", "label": "Personal", "enabled": True},
            {"name": "sales1", "label": "Shop A", "enabled": True},
        ])
        monkeypatch.setattr(
            api, "_session_statuses",
            lambda required=None: {"default": "WORKING", "sales1": "SCAN_QR_CODE"},
        )

        visited = []
        monkeypatch.setattr(
            api, "_run_one_account",
            lambda account, *a: visited.append(account["name"]),
        )
        api._worker_main(12988, 12990, "orders.csv", "csv", True, False)

        # Only the linked account was scanned.
        assert visited == ["default"]

    def test_nothing_is_scanned_when_no_account_is_ticked(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch, [
            {"name": "default", "label": "Personal", "enabled": False},
        ])
        visited = []
        monkeypatch.setattr(
            api, "_run_one_account",
            lambda account, *a: visited.append(account["name"]),
        )
        api._worker_main(12988, 12990, "orders.csv", "csv", True, False)
        assert visited == []

    def test_an_account_missing_from_the_server_is_not_recreated(
        self, tmp_path, monkeypatch
    ):
        """A session deleted in WAHA stays deleted (Jeetu1).

        The run skips it with a clear message instead of quietly creating the
        session again — that is what made a dead account look alive.
        """
        api = self._api(tmp_path, monkeypatch, [
            {"name": "gg", "label": "Andro", "enabled": True},
            {"name": "Jeetu1", "label": "Jeetu1", "enabled": True},
        ])
        monkeypatch.setattr(
            api, "_session_statuses", lambda required=None: {"gg": "WORKING"}
        )

        visited = []
        messages = []
        monkeypatch.setattr(api, "_emit_log", messages.append)
        monkeypatch.setattr(
            api, "_run_one_account",
            lambda account, *a: visited.append(account["name"]),
        )

        import whatsapp.api_client as api_client

        def must_not_be_used(*a, **k):
            raise AssertionError("the run must not recreate a deleted session")

        monkeypatch.setattr(api_client, "WhatsAppAPIClient", must_not_be_used)
        api._worker_main(12988, 12990, "orders.csv", "csv", True, False)
        assert visited == ["gg"]
        assert "Jeetu1 (Jeetu1) is not on the WhatsApp server" in "\n".join(messages)

    def test_an_unreachable_engine_stops_the_run_with_a_message(
        self, tmp_path, monkeypatch
    ):
        """No sessions at all means WAHA did not answer — say so, do nothing."""
        api = self._api(tmp_path, monkeypatch, [
            {"name": "gg", "label": "Andro", "enabled": True},
        ])
        monkeypatch.setattr(api, "_session_statuses", lambda required=None: {})

        visited = []
        messages = []
        monkeypatch.setattr(api, "_emit_log", messages.append)
        monkeypatch.setattr(
            api, "_run_one_account",
            lambda account, *a: visited.append(account["name"]),
        )
        api._worker_main(12988, 12990, "orders.csv", "csv", True, False)
        assert visited == []
        assert "the WhatsApp engine did not answer" in "\n".join(messages)

# ---------------------------------------------------------------------------
# The Dashboard "Collecting from" strip
# ---------------------------------------------------------------------------
class TestDashboardAccountStrip:
    """The page and the script must agree on the account summary elements."""

    def _files(self):
        with open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8") as fh:
            script = fh.read()
        return html, script

    def _css(self):
        with open(os.path.join(ROOT, "ui", "style.css"), encoding="utf-8") as fh:
            return fh.read()

    def test_the_strip_elements_exist(self):
        html, script = self._files()
        assert 'id="accounts-strip"' in html
        for element in (
            "accounts-strip-name",
            "btn-accounts-strip-settings",
            "accounts-dirty",
        ):
            assert f'id="{element}"' in html, element
            assert f'"{element}"' in script, element

    def test_the_summary_is_rendered_and_refreshed(self):
        _html, script = self._files()
        assert "function renderAccountSummary(" in script
        assert "function loadAccountSummary(" in script
        # Loaded on start and after saving the tick boxes.
        assert "loadAccountSummary();" in script
        assert "loadAccountSummary();\n" in script
        # A tick that was not saved yet is called out.
        assert "setAccountsDirty(true)" in script
        assert "setAccountsDirty(false)" in script

    def test_a_session_the_server_lost_is_not_shown_as_collecting(self):
        """The Dashboard only lists live sessions (Jeetu1 deleted in WAHA)."""
        _html, script = self._files()
        assert "function accountIsLive(" in script
        assert "function liveAccountRows(" in script
        assert "accountsServerOk = info.server_ok === true" in script
        # The header strip and the nav tree both filter through it.
        assert "const rows = liveAccountRows(accounts);" in script
        assert "const rows = liveAccountRows(all);" in script
        # The list is re-read on the Dashboard and on a timer, so a session
        # deleted in WAHA disappears without a restart.
        assert 'if (name === "dashboard") loadAccountSummary();' in script
        assert "function startAccountsPolling(" in script
        assert "startAccountsPolling();" in script
        # Settings is manual: the once-a-minute summary never touches the
        # account card while that pane is open.
        assert 'if (settings && !settings.classList.contains("hidden")) return;' in script

    def test_the_account_list_is_live_not_a_memory(self):
        """Settings shows the WAHA sessions themselves — deleted ones are gone.

        The backend drops a configured account the server no longer lists and
        prunes config.yaml, so there is no stale row and no "Remove stale"
        action left to maintain.
        """
        html, script = self._files()
        assert 'id="btn-prune-accounts"' not in html
        assert "function onPruneAccounts(" not in script
        assert "function renderPruneAccounts(" not in script
        assert '" is-stale"' not in script
        assert ".account-row.is-stale" not in self._css()
        # The card tells the seller the list is on-demand data.
        assert "read when the pane opens" in html

    def test_the_account_card_refreshes_only_when_the_seller_asks(self):
        html, script = self._files()
        css = self._css()
        # No background live loop and no "Live · 2s" pill.
        assert "ACCOUNTS_LIVE_MS" not in script
        assert "startSettingsAccountsLive" not in script
        assert "function settingsAccountsVisible(" not in script
        assert 'id="btn-refresh-accounts"' not in html
        assert "Live · 2s" not in html
        assert "accounts-live-dot" not in html
        assert "accounts-live-pulse" not in css
        # The hero button is the one manual control, with a two-second floor
        # and a green two-second confirmation.
        assert 'id="wa-refresh-label"' in html
        assert "const ACCOUNTS_REFRESH_MIN_MS = 2000;" in script
        assert "const ACCOUNTS_REFRESH_DONE_MS = 2000;" in script
        assert "function onWhatsAppCheck(" in script
        assert "setRefreshButtonState(\"refreshing\", \"Refreshing...\")" in script
        assert "✓ Updated" in script
        assert "Refresh failed" in script
        assert "btn.disabled = state !== \"idle\";" in script
        assert "#btn-wa-check.is-updated" in css
        assert "#btn-wa-check.is-refreshing .fa-arrows-rotate" in css
        assert "accounts-refresh-spin" in css
        assert '$("btn-wa-check").addEventListener("click", onWhatsAppCheck);' in script
        # The manual click still refuses to wipe unsaved tick boxes.
        assert "loadAccounts({ manual: true })" in script

    def test_the_qr_modal_reports_real_errors_and_closes_on_the_event(self):
        _html, script = self._files()
        # The bridge call is direct so a thrown exception keeps its message.
        assert "async function requestAccountQr(" in script
        assert "res = await requestAccountQr(name);" in script
        assert 'No QR code: " + (reason || "unknown error")' not in script
        assert "the engine returned no reason" in script
        # neonize pushes pair completion, and the JS closes the modal at once.
        assert "function onWhatsAppLinked(" in script
        assert "function markAccountLinked(" in script

    def test_remove_uses_the_backend_and_the_neonize_ui_has_no_waha_fields(self):
        html, script = self._files()
        assert "function onRemoveAccount(" in script
        assert "delete_whatsapp_account" in script
        # The product is neonize-only: the old WAHA fields are gone.
        for element in ("set-url", "set-key", "set-session", "btn-auto-detect",
                        "btn-save-settings", "settings-msg"):
            assert f'id="{element}"' not in html, element
        assert "Built-in WhatsApp" in html
        assert 'id="wa-provider-name"' in html
        assert 'id="wa-provider-note"' in html

    def test_the_dashboard_carries_a_live_whatsapp_manager(self):
        """The header pill opens a live panel and the right column has a card.

        Both are painted from ``renderAccountSummary()`` so the pill, the nav,
        the panel, the card and Settings never disagree; switching is exactly
        one ticked account and goes through the same save bridge.
        """
        html, script = self._files()
        # The pill is the button that opens the manager.
        assert 'id="btn-accounts-strip"' in html
        assert 'aria-controls="wa-panel"' in html
        # The popover and the dashboard card exist.  The card was reduced to
        # its state chip + target line + Manage-accounts link (the seller's
        # request): the session list and the card's refresh button are gone.
        for element in ("wa-panel", "wa-panel-list", "btn-wa-panel-refresh",
                        "btn-wa-panel-close", "btn-wa-panel-settings",
                        "wa-dash-state", "wa-dash-hint",
                        "btn-wa-dash-settings"):
            assert f'id="{element}"' in html, element
        for element in ("wa-dash-list", "btn-wa-dash-refresh",
                        "btn-wa-dash-new", "btn-wa-dash-ar"):
            assert f'id="{element}"' not in html, element
        assert "function renderWaPanel(" in script
        assert "function renderWaDashCard(" in script
        assert "function openWaPanel(" in script
        assert "function closeWaPanel(" in script
        assert "function switchWhatsApp(" in script
        assert "function waContactsInfo(" in script
        # One active account: every other one is written as disabled.
        assert "enabled: a.name === account" in script
        # The panel is the only auto-refreshing account view.
        assert "const WA_PANEL_POLL_MS = 8000;" in script
        assert "if (!waPanelOpen) return;" in script
        # The card no longer offers a collapse control: every account shows.
        assert 'id="btn-wa-dash-toggle"' not in html
        assert "function setWaDashCollapsed(" not in script


class TestSessionsSnapshot:
    """``list_sessions_checked`` separates "gone" from "no server"."""

    def _client(self):
        from whatsapp.api_client import WhatsAppAPIClient

        return WhatsAppAPIClient(base_url="http://localhost:3001")

    def test_an_answer_reports_the_sessions(self, monkeypatch):
        client = self._client()

        class Resp:
            @staticmethod
            def json():
                return [{
                    "name": "gg",
                    "status": "WORKING",
                    "me": {"pushName": "Andro"},
                }]

        monkeypatch.setattr(client, "_request", lambda *a, **k: Resp())
        ok, sessions = client.list_sessions_checked(retries=0)
        assert ok is True
        assert sessions == [{"name": "gg", "status": "WORKING", "me": "Andro"}]

    def test_an_empty_answer_is_still_an_answer(self, monkeypatch):
        client = self._client()

        class Resp:
            @staticmethod
            def json():
                return []

        monkeypatch.setattr(client, "_request", lambda *a, **k: Resp())
        ok, sessions = client.list_sessions_checked(retries=0)
        assert ok is True
        assert sessions == []

    def test_a_dead_server_is_reported(self, monkeypatch):
        client = self._client()

        def boom(*a, **k):
            raise RuntimeError("connection refused")

        monkeypatch.setattr(client, "_request", boom)
        ok, sessions = client.list_sessions_checked(retries=0)
        assert ok is False
        assert sessions == []
        # The old contract is unchanged: list_sessions folds it into [].
        assert client.list_sessions(retries=0) == []

    def test_one_session_is_read_by_name(self, monkeypatch):
        client = self._client()
        paths = []

        class Resp:
            @staticmethod
            def json():
                return {
                    "name": "Jeetu",
                    "status": "STARTING",
                    "me": {"pushName": "customize"},
                }

        def fake_request(method, path, **kwargs):
            paths.append(path)
            return Resp()

        monkeypatch.setattr(client, "_request", fake_request)
        info = client.get_session("Jeetu")
        assert info == {"name": "Jeetu", "status": "STARTING", "me": "customize"}
        assert paths == ["/api/sessions/Jeetu"]

    def test_a_missing_session_is_a_404_not_an_outage(self, monkeypatch):
        """`None` is the definitive "WAHA does not have this session"."""
        from whatsapp.api_client import ChatNotFoundError

        client = self._client()

        def gone(*a, **k):
            raise ChatNotFoundError("404 Not Found")

        monkeypatch.setattr(client, "_request", gone)
        assert client.get_session("Jeetu1") is None

    def test_an_unknown_session_error_is_not_a_404(self, monkeypatch):
        """Any other failure must raise — the caller must not prune on doubt."""
        from whatsapp.api_client import WhatsAppAPIError

        client = self._client()

        def boom(*a, **k):
            raise WhatsAppAPIError("connection refused")

        monkeypatch.setattr(client, "_request", boom)
        with pytest.raises(WhatsAppAPIError):
            client.get_session("Jeetu")
