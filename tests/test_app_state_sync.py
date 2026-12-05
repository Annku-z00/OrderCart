"""WhatsApp app-state repair (the sync behind contact/chat names).

The seller names a chat on the phone with its internal order id; OrderCart
resolves that name through WhatsApp's saved contacts, which arrive through the
app state.  whatsmeow refuses to apply a patch when its local hash drifted
(``mismatching LTHash``) and keeps refusing on every reconnect.  The repair
tries a full download and, failing that, asks the phone for a recovery
snapshot — the same remedy the bundled neonize documents.
"""

import logging
import os
import threading
import time
from types import SimpleNamespace

import whatsapp.neonize_client as neonize_client
from whatsapp.neonize_client import NeonizeSession

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _FailingAppState:
    """One app-state client whose answers can be scripted per collection."""

    def __init__(self, failures=None, recoveries=()):
        self.failures = dict(failures or {})
        self.recoveries = []
        self.recover_ok = set(recoveries)
        self.calls = []

    def fetch_app_state(self, name, full_sync=False):
        self.calls.append((name, full_sync))
        key = (name, full_sync)
        error = self.failures.get(key)
        if error:
            raise RuntimeError(error)
        if name in self.recover_ok:
            # A recovery snapshot only becomes usable after the phone answers.
            raise RuntimeError("mismatching LTHash")

    def request_app_state_recovery(self, name):
        self.calls.append((name, "recovery"))
        if name not in self.recover_ok:
            raise RuntimeError("recovery unavailable")
        self.recoveries.append(name)


class _Client:
    def __init__(self, app_state):
        self.app_state = app_state
        self.contact = type("Contacts", (), {"get_all_contacts": lambda self: []})()

    def __getattr__(self, name):
        # fetch_app_state / request_app_state_recovery live on the client.
        return getattr(self.app_state, name)


def _session(tmp_path, app_state):
    session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
    session.client = _Client(app_state)
    return session


def test_hash_error_is_distinguished_from_a_network_error():
    assert NeonizeSession._is_app_state_hash_error(
        RuntimeError("failed to verify patch v174: mismatching LTHash")
    )
    assert NeonizeSession._is_app_state_hash_error(ValueError("mismatch LTHash"))
    assert not NeonizeSession._is_app_state_hash_error(
        TimeoutError("TLS handshake timeout")
    )


def test_a_full_sync_repairs_a_drifted_collection(tmp_path):
    state = _FailingAppState({
        ("regular_low", False): "mismatching LTHash",
    })
    session = _session(tmp_path, state)
    try:
        result = session.repair_app_state()
        assert result["ok"] is True
        assert result["repaired"] == ["regular_low"]
        assert result["recovery"] == []
        assert ("regular_low", True) in state.calls
        assert session.app_state_ok is True
    finally:
        session.store.close()


def test_an_unverifiable_collection_asks_the_phone_for_recovery(tmp_path):
    state = _FailingAppState(
        {
            ("regular_low", False): "mismatching LTHash",
            ("regular_low", True): "mismatching LTHash",
            ("regular_high", False): "mismatching LTHash",
            ("regular_high", True): "mismatching LTHash",
        },
        recoveries=("regular_low", "regular_high"),
    )
    session = _session(tmp_path, state)
    try:
        result = session.repair_app_state()
        assert result["ok"] is False  # only a snapshot from the phone can fix it
        assert result["recovery"] == ["regular_low", "regular_high"]
        assert state.recoveries == ["regular_low", "regular_high"]
        assert session.app_state_ok is False
    finally:
        session.store.close()


def test_a_network_error_is_never_treated_as_a_hash_mismatch(tmp_path):
    state = _FailingAppState({
        ("regular_low", False): "TLS handshake timeout",
    })
    session = _session(tmp_path, state)
    try:
        result = session.repair_app_state()
        assert result["ok"] is False
        assert result["repaired"] == []
        assert state.recoveries == []
        assert "regular_low" in result["errors"]
        assert ("regular_low", True) not in state.calls
    finally:
        session.store.close()


def test_repair_without_a_socket_reports_not_connected(tmp_path):
    session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
    try:
        result = session.repair_app_state()
        assert result["ok"] is False
        assert "not connected" in result["error"]
    finally:
        session.store.close()


def test_async_repair_rechecks_after_the_phone_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(neonize_client, "APP_STATE_RECOVERY_WAIT_SECONDS", 0.0)

    calls = []

    class _Phone:
        def __init__(self):
            self.answered = False

        def fetch_app_state(self, name, full_sync=False):
            calls.append((name, full_sync))
            if name != "regular_low":
                return None
            if not self.answered:
                raise RuntimeError("mismatching LTHash")
            return None

        def request_app_state_recovery(self, name):
            calls.append((name, "recovery"))
            self.answered = True

    state = _Phone()
    session = _session(tmp_path, state)
    try:
        session.repair_app_state_async()
        deadline = time.monotonic() + 5
        while session.app_state_repairing and time.monotonic() < deadline:
            time.sleep(0.02)
        assert session.app_state_ok is True
        assert ("regular_low", "recovery") in calls
        assert ("regular_low", False) in calls
    finally:
        session.store.close()


def test_async_repair_never_stacks_on_one_session(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    class _Slow:
        def fetch_app_state(self, name, full_sync=False):
            entered.set()
            release.wait(3)
            return None

        def request_app_state_recovery(self, name):
            return None

    session = _session(tmp_path, _Slow())
    try:
        session.repair_app_state_async()
        assert entered.wait(3)
        session.repair_app_state_async()  # must not start a second thread
        assert session.app_state_repairing is True
    finally:
        release.set()
        deadline = time.monotonic() + 5
        while session.app_state_repairing and time.monotonic() < deadline:
            time.sleep(0.02)
        session.store.close()


def test_the_account_card_exposes_a_manual_repair_action():
    with open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8") as fh:
        script = fh.read()
    with open(os.path.join(ROOT, "ui", "style.css"), encoding="utf-8") as fh:
        css = fh.read()
    assert "a.repair_whatsapp_sync(name)" in script
    assert 'fa-arrows-rotate' in script
    assert "row-edit.is-busy" in css


def test_the_bridge_repair_refuses_other_transports_and_unlinked_accounts(tmp_path):
    import main_web

    api = main_web.Api.__new__(main_web.Api)
    api.config = {"whatsapp_api": {"provider": "waha"}}
    assert api.repair_whatsapp_sync("gg")["ok"] is False
    api.config = {"whatsapp_api": {"provider": "neonize"}}
    assert api.repair_whatsapp_sync("")["ok"] is False


def test_repair_sync_wakes_a_linked_account_before_checking(tmp_path, monkeypatch):
    """The live bug: a paired account with 17k contacts said 'not linked'.

    The card learns this account is WORKING by starting its session.  The
    repair bridge used to read only ``logged_in.is_set()`` on a fresh session
    and refused the click before the socket was given a chance to reconnect.
    """
    import main_web
    import whatsapp.neonize_client as neon

    api = main_web.Api.__new__(main_web.Api)
    api.config = {"whatsapp_api": {"provider": "neonize"}}
    api.folders = {"state": str(tmp_path / "state")}
    api.logger = logging.getLogger("test-repair-sync")

    class Session:
        def __init__(self):
            self.logged_in = threading.Event()   # fresh process, not set yet
            self.connected = threading.Event()
            self.status = "DISCONNECTED"
            self.starts = 0
            self.repairs = 0
            self.syncs = 0
            self.store = SimpleNamespace(
                get_account=lambda name: {"status": "WORKING"}
            )

        def start(self):
            self.starts += 1

        def wait_connected(self, timeout=15.0):
            self.connected.set()
            return True

        def wait_logged_in(self, timeout=5.0):
            self.logged_in.set()
            return True

        def repair_app_state_async(self):
            self.repairs += 1

        def sync_contacts(self):
            self.syncs += 1
            return 17591

    session = Session()
    monkeypatch.setattr(neon, "get_session", lambda *a, **k: session)

    result = api.repair_whatsapp_sync("gg")

    assert result["ok"] is True
    assert result["started"] is True
    assert result["contacts"] == 17591
    assert session.starts == 1           # reconnect was actually attempted
    assert session.repairs == 1
    assert session.syncs == 1
    assert "not linked" not in str(result.get("error") or "")


def test_repair_sync_still_reports_a_truly_unlinked_account(tmp_path, monkeypatch):
    """The unified check must not turn a real QR-only account green."""
    import main_web
    import whatsapp.neonize_client as neon

    api = main_web.Api.__new__(main_web.Api)
    api.config = {"whatsapp_api": {"provider": "neonize"}}
    api.folders = {"state": str(tmp_path / "state")}
    api.logger = logging.getLogger("test-repair-sync")

    class Session:
        def __init__(self):
            self.logged_in = threading.Event()
            self.connected = threading.Event()
            self.status = "SCAN_QR_CODE"
            self.repairs = 0
            self.store = SimpleNamespace(
                get_account=lambda name: {"status": "SCAN_QR_CODE"}
            )

        def start(self):
            return None

        def wait_connected(self, timeout=15.0):
            return False

        def repair_app_state_async(self):
            self.repairs += 1

    session = Session()
    monkeypatch.setattr(neon, "get_session", lambda *a, **k: session)

    result = api.repair_whatsapp_sync("jeet45")

    assert result["ok"] is False
    assert result["status"] == "SCAN_QR_CODE"
    assert "jeet45" in result["error"]
    assert session.repairs == 0
