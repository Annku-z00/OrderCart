"""
tests/test_licence_binding.py
=============================

**One licence key, one PC** - the device binding has to survive the trip from
the seller's machine to the customer's.

The bug this pins
-----------------
A licence is bound to a machine (``licence/device.py`` produces
``d_<16 hex>``).  That binding lived in ``keymaker/clients.json`` and in the
*signed licence file*, and the customer's app reads neither of them when the
customer types a key: the only document it downloads is the published ledger
(``keymaker/licenses.json``).  The ledger did not carry ``device_id``, so

* a short key activated on **every** PC that typed it (each one writing the id
  of that PC into its own ``state/licence.json``),
* ``keymaker reset-device`` / ``add-client --device-id`` had no effect on an
  app activated with a key, and
* a key bound to PC A kept running on PC B as long as the ledger said
  ``active``.

What is asserted here
---------------------
* the ledger row carries ``device_id`` (seller side, ``keymaker/store.py``);
* a key-only activation is refused on a PC the licence is not bound to, and an
  *unbound* licence may still be claimed by the first PC (the usual flow:
  issue the key, the customer sends the device id, the seller binds it);
* **every start** re-checks that binding, so a bind that happens later closes
  the door on the other machine - also for a signed licence file;
* an unknowable device id and an older ledger without the field stay lenient:
  this must never lock a paying customer out;
* the bridge refuses to start a run while the licence is not trusted
  (``Api._licence_gate``), so the overlay is not the only border.

Everything runs offline: the "network" is a fake fetch over signed bytes.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import main_web
from keymaker import crypto as seller_crypto
from keymaker.store import ClientStore
from licence import LICENCE_LEDGER_URL
from licence.verifier import LicenceVerifier
from main_web import Api
from licence import crypto as licence_crypto

#: A fixed "today" so expiry stays deterministic forever.
TODAY = date(2026, 11, 9)
NOW = datetime(2026, 11, 9, 12, 0, 0)

#: The PC the test runs on, and the one the seller bound the licence to.
DEVICE = "d_0123456789abcdef"
OTHER_DEVICE = "d_fedcba9876543210"


def clock_dt() -> datetime:
    return NOW


# ---------------------------------------------------------------------------
# Helpers (the seller's side, and a verifier with a fake network)
# ---------------------------------------------------------------------------
@pytest.fixture()
def seller(tmp_path: Path) -> ClientStore:
    """A KeyMaker store with a throwaway keypair."""
    return ClientStore(tmp_path / "keymaker", clock=clock_dt, create_keypair=True)


def public_key_text(store: ClientStore) -> str:
    """The base64 public key exactly as OrderCart embeds it."""
    text = store.public_key_path.read_text(encoding="ascii")
    return [line.strip() for line in text.splitlines() if line.strip()][-1]


def ledger_document(store: ClientStore) -> dict:
    """Sign the current client list the way ``keymaker publish`` does."""
    payload = seller_crypto.ledger_payload(
        store.ledger_entries(), generated_at=NOW.isoformat()
    )
    return seller_crypto.sign_ledger(store.private_key, payload)


def ledger_bytes(store: ClientStore) -> bytes:
    return json.dumps(ledger_document(store)).encode("utf-8")


def ledger_without_device(store: ClientStore) -> bytes:
    """A ledger as published *before* the device id was added to the row."""
    payload = seller_crypto.ledger_payload(
        store.ledger_entries(), generated_at=NOW.isoformat()
    )
    for entry in payload["entries"]:
        entry.pop("device_id", None)
    document = seller_crypto.sign_ledger(store.private_key, payload)
    return json.dumps(document).encode("utf-8")


def make_verifier(
    state_dir: Path,
    public_key: str,
    ledger: bytes = b"",
    *,
    device: str = DEVICE,
) -> LicenceVerifier:
    """A verifier whose network is a fake returning ``ledger``."""

    def fetch(url: str, timeout: float):
        return 200, ledger

    return LicenceVerifier(
        str(state_dir),
        public_key,
        LICENCE_LEDGER_URL,
        fetch=fetch,
        clock=lambda: TODAY,
        device=lambda: device,
    )


def issue(seller: ClientStore, name: str = "Priya Sharma"):
    """Add a client and issue its first key; ``(client, key)``."""
    return seller.add_client(name, plan="yearly", contact="9000000000")


# ---------------------------------------------------------------------------
# The seller's ledger carries the binding
# ---------------------------------------------------------------------------
def test_the_ledger_row_carries_the_bound_device(seller):
    client, _ = issue(seller)
    seller.bind_device(client.id, OTHER_DEVICE)

    ok, reason, entries = licence_crypto.verify_ledger(
        seller.public_key, ledger_document(seller)
    )
    assert ok, reason
    assert [entry["device_id"] for entry in entries.values()] == [OTHER_DEVICE]


# ---------------------------------------------------------------------------
# Key-only activation
# ---------------------------------------------------------------------------
def test_an_unbound_licence_is_claimed_by_the_first_pc(seller, tmp_path):
    """The normal flow: issue the key, bind it afterwards."""
    _, key = issue(seller)
    verifier = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(seller)
    )

    result = verifier.activate(key)
    assert result["ok"] is True, result
    # …and the machine that claimed it is recorded, so a later ledger row
    # naming this PC matches it.
    stored = json.loads((tmp_path / "s" / "licence.json").read_text("utf-8"))
    assert stored["device_id"] == DEVICE
    assert stored["record"]["payload"]["device_id"] == DEVICE


def test_a_key_bound_to_another_pc_is_refused(seller, tmp_path):
    client, key = issue(seller)
    seller.bind_device(client.id, OTHER_DEVICE)

    verifier = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(seller)
    )
    result = verifier.activate(key)

    assert result["ok"] is False
    assert result["code"] == "wrong_device"
    assert OTHER_DEVICE in result["reason"]
    # Nothing was stored: the customer can retry on the right PC.
    assert verifier.store.record() is None


def test_the_key_only_activation_records_the_sellers_binding(seller, tmp_path):
    client, key = issue(seller)
    seller.bind_device(client.id, DEVICE)      # this very PC

    verifier = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(seller)
    )
    assert verifier.activate(key)["ok"] is True

    stored = json.loads((tmp_path / "s" / "licence.json").read_text("utf-8"))
    assert stored["record"]["payload"]["device_id"] == DEVICE


# ---------------------------------------------------------------------------
# …and every start re-checks it
# ---------------------------------------------------------------------------
def test_a_later_binding_closes_the_other_machine(seller, tmp_path):
    """Activated while unbound, then the seller binds the *other* PC."""
    client, key = issue(seller)
    state = tmp_path / "s"
    verifier = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    assert verifier.activate(key)["ok"] is True
    assert verifier.status()["trusted"] is True

    seller.bind_device(client.id, OTHER_DEVICE)
    later = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    status = later.status()

    assert status["trusted"] is False
    assert status["code"] == "wrong_device"
    assert OTHER_DEVICE in status["reason"]
    assert status["activated"] is True      # the record is still there to fix


def test_a_licence_bound_to_this_pc_keeps_running(seller, tmp_path):
    client, key = issue(seller)
    seller.bind_device(client.id, DEVICE)
    state = tmp_path / "s"

    verifier = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    assert verifier.activate(key)["ok"] is True
    restarted = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    assert restarted.status()["trusted"] is True


def test_a_signed_licence_cannot_duck_a_later_binding(seller, tmp_path):
    """A ``licence.json`` signed before the bind must not outlive it."""
    client, key = issue(seller)
    record = seller.license_record(client.id)
    state = tmp_path / "s"

    verifier = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    assert verifier.activate(key, record)["ok"] is True

    seller.bind_device(client.id, OTHER_DEVICE)
    later = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    status = later.status()

    assert status["trusted"] is False
    assert status["code"] == "wrong_device"


# ---------------------------------------------------------------------------
# The lenient paths - never lock a paying customer out by accident
# ---------------------------------------------------------------------------
def test_an_old_ledger_without_a_device_id_still_activates(seller, tmp_path):
    """Ledgers published before this change carry no ``device_id`` at all."""
    client, key = issue(seller)
    seller.bind_device(client.id, OTHER_DEVICE)
    state = tmp_path / "s"

    verifier = make_verifier(
        state, public_key_text(seller), ledger_without_device(seller)
    )
    result = verifier.activate(key)

    assert result["ok"] is True, result
    # The old row cannot contradict this machine, so it does not: the app
    # keeps working until the seller republishes.
    assert verifier.status()["trusted"] is True


def test_an_unknowable_device_id_never_locks_anybody_out(seller, tmp_path):
    """A VM without a MachineGuid reports ``""`` - that is not a mismatch."""
    client, key = issue(seller)
    seller.bind_device(client.id, OTHER_DEVICE)

    verifier = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(seller), device=""
    )
    assert verifier.activate(key)["ok"] is True
    assert verifier.status()["trusted"] is True


def test_a_hand_typed_legacy_device_value_never_locks_anybody_out(seller, tmp_path):
    """``clients.json`` may hold a placeholder the app could not produce.

    ``PC-1`` is what a seller typed by hand before ``bind-device`` existed.
    The app's own id is ``d_<hex>``; comparing the two would refuse a paying
    customer over data their machine could not have written, so a value that is
    not an app device id is simply not enforced.
    """
    client, key = issue(seller)
    client.device_id = "PC-1"                  # hand-typed, not from the app

    verifier = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(seller)
    )
    assert verifier.activate(key)["ok"] is True
    assert verifier.status()["trusted"] is True


# ---------------------------------------------------------------------------
# The bridge gate: the overlay is not the only border
# ---------------------------------------------------------------------------
class _FakeLicence:
    """A licence checker with a canned status, for the bridge tests."""

    def __init__(self, status: dict, revoked: bool = False) -> None:
        self._status = status
        self.store = SimpleNamespace(is_revoked_locally=lambda: revoked)

    def status(self, check_online: bool = True) -> dict:
        return dict(self._status)


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """An :class:`Api` whose root and worker are fakes (no window, no run).

    These tests cover the **legacy** Ed25519 gate, so the strict msguard gate is
    pinned to "this build has no signing key" - otherwise a build that embeds
    the real public key would make the msguard gate take over and these fakes
    would never be consulted.
    """
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: False)
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    instance = Api()
    instance.config.setdefault("output", {})
    instance.config["output"]["default_file"] = str(tmp_path / "orders.txt")
    monkeypatch.setattr(instance, "_worker_main", lambda *a, **k: None)
    return instance


def test_the_run_is_refused_without_a_trusted_licence(api, monkeypatch):
    """A page that skipped the overlay must not be able to collect orders."""
    monkeypatch.setattr(
        api,
        "_licence",
        _FakeLicence(
            {
                "trusted": False,
                "activated": False,
                "code": "not_activated",
                "reason": "no licence is activated on this PC",
            }
        ),
    )
    result = api.start_extraction("10", "12", False, False)

    assert result["ok"] is False
    assert "no licence is activated" in result["error"]
    assert api._running.is_set() is False


def test_a_revoked_licence_cannot_start_a_run(api, monkeypatch):
    """A cached *revoked* refuses even when the ledger is unreachable."""
    monkeypatch.setattr(
        api,
        "_licence",
        _FakeLicence({"trusted": True, "activated": True}, revoked=True),
    )
    result = api.start_extraction("10", "12", False, False)

    assert result["ok"] is False
    assert "revoked" in result["error"]
    assert api._running.is_set() is False


def test_a_licence_read_that_raises_never_locks_the_app(api, monkeypatch):
    """A broken state folder warns; it must not stop the seller's run."""

    class _Broken:
        store = SimpleNamespace(is_revoked_locally=lambda: False)

        def status(self, check_online: bool = True) -> dict:
            raise OSError("state folder is on a dead network share")

    monkeypatch.setattr(api, "_licence", _Broken())
    assert api._licence_gate() == ""


def test_a_concurrent_second_start_never_replaces_the_control(api, monkeypatch):
    """Two bridge calls at once: the second is refused, worker 1 keeps its control.

    Without the ``_run_start_lock`` guard both calls could pass the
    ``_running`` check and race for ``self._control`` - the Stop button would
    then stop the phantom run while the real worker became unstoppable.
    """
    import threading as _threading

    seen = []
    first_entered = _threading.Event()

    def fake_worker(*args, **kwargs):
        seen.append(args)
        first_entered.set()
        # Hold the run open while the second call races in.
        api._worker_main_done.wait(timeout=5)

    monkeypatch.setattr(api, "_worker_main", fake_worker)
    monkeypatch.setattr(
        api,
        "_licence",
        _FakeLicence({"trusted": True, "activated": True}, revoked=False),
    )
    api._worker_main_done = _threading.Event()

    outcome = {}

    def second_call():
        outcome["res"] = api.start_extraction("10", "12", False, False)

    first = api.start_extraction("10", "12", False, False)
    assert first["ok"] is True
    assert first_entered.wait(timeout=5)

    # A run is already in progress: the second call must be refused, and the
    # first run's control object must not have been replaced underneath it.
    control_before = api._control
    thread = _threading.Thread(target=second_call)
    thread.start()
    thread.join(timeout=5)
    assert outcome["res"]["ok"] is False
    assert api._control is control_before

    api._worker_main_done.set()
    if api._worker is not None:
        api._worker.join(timeout=5)
    assert seen


def test_a_trusted_licence_starts_the_run(api, monkeypatch):
    seen = {}

    def fake_worker(*args, **kwargs):
        seen["args"] = args

    monkeypatch.setattr(api, "_worker_main", fake_worker)
    monkeypatch.setattr(
        api,
        "_licence",
        _FakeLicence({"trusted": True, "activated": True}, revoked=False),
    )
    result = api.start_extraction("10", "12", False, False)

    assert result["ok"] is True
    if api._worker is not None:
        api._worker.join(timeout=5)
    assert seen.get("args") is not None

