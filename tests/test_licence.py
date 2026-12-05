"""
tests/test_licence.py
=====================

Tests for the customer-side licence system (``licence/``) — the replacement for
the old username / password login.

What is covered
---------------
* the key format (``OC-XXXX-XXXX-XXXX``) and its normalisation;
* the signed **licence record** path: activate this PC once, then run offline
  forever (signature + expiry + device binding);
* the **online ledger** path: a key with no signed file is proven by the
  seller's published list, and a *revoke* there stops the app on the next check;
* the three-tier offline policy (``require_online`` fails closed,
  ``offline_grace_days`` fails open with a warning);
* the device binding (a licence for another PC is refused);
* the seller-side ``publish`` command produces a ledger the customer side
  accepts (both sides of the contract, in one test);
* ``licence_summary()`` and ``verifier_from_config()``;
* the *once* promise: activation is stored, so a second launch needs no key.

Everything runs against a temp state dir with an in-memory keypair: no network,
no real clock, no real machine id.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest

from keymaker import crypto as seller_crypto
from keymaker.store import ClientStore
from licence import LICENCE_LEDGER_URL, licence_summary
from licence import crypto as cust_crypto
from licence.store import (
    ONLINE_EXPIRED,
    ONLINE_OK,
    ONLINE_REVOKED,
    LicenceStore,
)
from licence.verifier import LicenceVerifier, verifier_from_config

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

#: A fixed "today" so expiry tests stay deterministic forever.
TODAY = date(2026, 11, 9)
NOW = datetime(2026, 11, 9, 12, 0, 0)

#: The device id the fake probe always reports.
DEVICE = "d_0123456789abcdef"
#: A different machine, for the "this key is bound elsewhere" tests.
OTHER_DEVICE = "d_fedcba9876543210"


def clock_date() -> date:
    return TODAY


def clock_dt() -> datetime:
    return NOW


@pytest.fixture()
def seller(tmp_path: Path) -> ClientStore:
    """A KeyMaker store with a throwaway keypair (the seller's side)."""
    return ClientStore(
        tmp_path / "keymaker", clock=clock_dt, create_keypair=True
    )


def public_key_text(store: ClientStore) -> str:
    """The public key as the app embeds it (base64 text, not bytes).

    ``public.key`` carries three comment lines above the base64 body, so the
    last non-blank line is the key itself.
    """
    text = store.public_key_path.read_text(encoding="ascii")
    return [line.strip() for line in text.splitlines() if line.strip()][-1]


def ledger_document(store: ClientStore) -> dict:
    """Sign the current client list exactly like ``keymaker publish`` does."""
    payload = seller_crypto.ledger_payload(
        store.ledger_entries(), generated_at=NOW.isoformat()
    )
    return seller_crypto.sign_ledger(store.private_key, payload)


def ledger_bytes(store: ClientStore) -> bytes:
    return json.dumps(ledger_document(store)).encode("utf-8")


def make_verifier(
    state_dir: Path,
    public_key: str,
    ledger: bytes = b"",
    *,
    require_online: bool = False,
    offline_grace_days: int = 7,
    device: str = DEVICE,
    offline: bool = False,
    today: date = TODAY,
) -> LicenceVerifier:
    """A verifier whose network is a fake returning ``ledger``."""

    def fetch(url: str, timeout: float):
        if offline:
            raise OSError("no route to host")
        return 200, ledger

    return LicenceVerifier(
        str(state_dir),
        public_key,
        LICENCE_LEDGER_URL,
        require_online=require_online,
        offline_grace_days=offline_grace_days,
        fetch=fetch,
        clock=lambda: today,
        device=lambda: device,
    )


def issue(seller: ClientStore, name: str = "Priya Sharma", plan: str = "yearly"):
    """Add a client and issue its first key.  Returns ``(client, key)``.

    ``ClientStore.add_client()`` already mints the first key, so there is no
    second ``generate_key()`` call here (that would rotate and invalidate it).
    """
    return seller.add_client(name, plan=plan, contact="9000000000")


def record_for(seller: ClientStore, client) -> dict:
    """The signed licence file the seller would send for ``client``.

    ``ClientStore.license_record()`` takes a *reference* (an id, or a unique
    name), so the tests pass ``client.id``.
    """
    return seller.license_record(client.id)


# ---------------------------------------------------------------------------
# Key format
# ---------------------------------------------------------------------------


def test_key_format_is_three_groups_of_four(seller):
    _, key = issue(seller)
    assert cust_crypto.KEY_RE.match(key), key
    # 12-character body in three groups of four, plus the OC- prefix and the
    # two inner dashes: 2 + 1 + 12 + 2 == 17.
    assert len(key) == 17, key
    assert key.startswith("OC-")
    assert len(key.split("-")) == 4
    assert all(len(part) == 4 for part in key[3:].split("-"))


def test_normalize_key_accepts_sloppy_input(seller):
    _, key = issue(seller)
    body = key[3:].replace("-", "")

    for variant in (key, key.lower(), body, f"oc-{body[:4]}-{body[4:8]}-{body[8:]}"):
        assert cust_crypto.normalize_key(variant) == key

    # Spaces, dots and tabs are tolerated (people copy keys out of a message).
    assert cust_crypto.normalize_key(key.replace("-", " ")) == key
    assert cust_crypto.normalize_key(f"  {key}  ") == key


def test_normalize_key_rejects_junk():
    for bad in ("", "   ", "OC-", "hello", "OC-1234-5678", "OC-0000-0000-0000"):
        with pytest.raises(ValueError):
            cust_crypto.normalize_key(bad)


def test_key_hint_never_shows_the_whole_key(seller):
    _, key = issue(seller)
    hint = cust_crypto.key_hint(key)
    assert hint
    assert key not in hint
    assert hint.endswith(key[-4:])


# ---------------------------------------------------------------------------
# The signed licence file path (offline-provable)
# ---------------------------------------------------------------------------


def test_signed_licence_activates_and_survives_a_relaunch(seller, tmp_path):
    client, key = issue(seller)
    record = record_for(seller, client)
    pub = public_key_text(seller)
    state = tmp_path / "state"

    verifier = make_verifier(state, pub)
    before = verifier.status()
    assert before["activated"] is False
    assert before["trusted"] is False
    assert before["code"] == "not_activated"

    result = verifier.activate(key, record)
    assert result["ok"] is True, result
    assert result["name"] == "Priya Sharma"
    assert result["plan"] == "yearly"

    # No ledger is reachable in this verifier (``make_verifier`` with no
    # ledger bytes answers 200 with an empty body -> an unusable ledger), so
    # the signed record still runs under the offline grace: trusted, warned.
    status = verifier.status()
    assert status["trusted"] is True
    assert status["code"] == "offline_ok"
    assert status["warn"] is True
    assert status["activated"] is True
    assert status["key_hint"].endswith(key[-4:])
    assert status["device_id"] == DEVICE

    # A *new* verifier over the same folder == the next launch.  No key is
    # asked for again: the record on disk is verified on its own.
    again = make_verifier(state, pub)
    assert again.status()["trusted"] is True
    assert again.status()["activated"] is True


def test_activation_leaves_a_readable_state_file(seller, tmp_path):
    client, key = issue(seller)
    state = tmp_path / "state"
    make_verifier(state, public_key_text(seller)).activate(
        key, record_for(seller, client)
    )

    path = state / "licence.json"
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["record"]["payload"]["key"] == key
    assert data["device_id"] == DEVICE
    assert data["activated_at"]


def test_tampered_record_is_refused(seller, tmp_path):
    client, key = issue(seller)
    record = record_for(seller, client)
    pub = public_key_text(seller)
    state = tmp_path / "state"

    verifier = make_verifier(state, pub)
    assert verifier.activate(key, record)["ok"] is True

    # Someone edits the stored name / expiry by hand: the signature no longer
    # matches, so the next start must refuse.
    path = state / "licence.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["record"]["payload"]["expires_at"] = "2099-01-01"
    path.write_text(json.dumps(data), encoding="utf-8")

    status = make_verifier(state, pub).status()
    assert status["trusted"] is False
    assert status["code"] == "invalid_signature"


def test_a_record_for_another_key_is_refused(seller, tmp_path):
    client_a, key_a = issue(seller, "Priya Sharma")
    client_b, _key_b = issue(seller, "Ravi Kumar")
    pub = public_key_text(seller)

    # The file of client B, activated with the key of client A.
    result = make_verifier(tmp_path / "s", pub).activate(
        key_a, record_for(seller, client_b)
    )
    assert result["ok"] is False
    assert result["code"] == "key_mismatch"


def test_a_licence_bound_to_another_pc_is_refused(seller, tmp_path):
    client, key = issue(seller)
    # Bind the signed record to a different machine.
    client.device_id = OTHER_DEVICE
    record = record_for(seller, client)

    result = make_verifier(tmp_path / "s", public_key_text(seller)).activate(key, record)
    assert result["ok"] is False
    assert result["code"] == "wrong_device"


def test_an_expired_signed_licence_is_refused(seller, tmp_path):
    client, key = issue(seller)
    client.expires_at = "2020-01-01"  # in the past relative to TODAY
    record = record_for(seller, client)

    result = make_verifier(tmp_path / "s", public_key_text(seller)).activate(key, record)
    assert result["ok"] is False
    assert result["code"] == "expired"


def test_an_unreadable_expiry_is_bad_expiry_not_expired(seller, tmp_path):
    client, key = issue(seller)
    client.expires_at = "the end of time"
    record = record_for(seller, client)

    result = make_verifier(tmp_path / "s", public_key_text(seller)).activate(key, record)
    assert result["ok"] is False
    assert result["code"] == "bad_expiry"
    assert "unreadable" in result["reason"]


def test_a_lifetime_licence_never_expires(seller, tmp_path):
    client, key = issue(seller, plan="lifetime")
    assert client.expires_at == ""
    record = record_for(seller, client)

    verifier = make_verifier(tmp_path / "s", public_key_text(seller))
    assert verifier.activate(key, record)["ok"] is True

    status = verifier.status()
    assert status["trusted"] is True
    assert status["lifetime"] is True
    assert status["days_left"] is None


# ---------------------------------------------------------------------------
# The online ledger path (key only — no signed file)
# ---------------------------------------------------------------------------


def test_a_bare_key_activates_against_the_published_ledger(seller, tmp_path):
    client, key = issue(seller, "Anita Rao", plan="monthly")
    pub = public_key_text(seller)

    verifier = make_verifier(tmp_path / "s", pub, ledger_bytes(seller))
    result = verifier.activate(key)
    assert result["ok"] is True, result
    assert result["name"] == "Anita Rao"
    assert result["plan"] == "monthly"

    # The proof is the ledger, so no signature is stored: the next start asks
    # the ledger again rather than trusting a local envelope.
    stored = json.loads((tmp_path / "s" / "licence.json").read_text(encoding="utf-8"))
    assert stored["record"]["signature"] == ""

    assert make_verifier(tmp_path / "s", pub, ledger_bytes(seller)).status()["trusted"]


def test_a_key_missing_from_the_ledger_is_refused(seller, tmp_path):
    """A correctly signed ledger that simply does not list this key."""
    client, key = issue(seller, "Priya Sharma")
    # Someone else is in the list; this key is not (it was reissued / deleted
    # on the seller's side).  The ledger itself is genuine.
    issue(seller, "Somebody Else")
    seller.delete(client.id)

    result = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(seller)
    ).activate(key)
    assert result["ok"] is False
    assert result["code"] == "not_listed"


def test_a_ledger_signed_by_another_key_is_refused(seller, tmp_path):
    """A second seller store has a different private key -> unusable ledger."""
    _, key = issue(seller)
    other = ClientStore(tmp_path / "other", clock=clock_dt, create_keypair=True)
    issue(other, "Somebody Else")

    result = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(other)
    ).activate(key)
    assert result["ok"] is False
    assert result["code"] == "bad_ledger"


def test_a_passing_verdict_always_carries_trusted_true(seller, tmp_path):
    """Every acceptance must say ``trusted: True``, never leave it missing.

    ``activate()`` hands its verdict straight to the activation screen, which
    reads ``trusted`` to decide whether to close the overlay - a missing key
    used to read as ``None`` and the customer saw the form again after a
    perfectly good activation.
    """
    _client, key = issue(seller)
    pub = public_key_text(seller)
    verdict = make_verifier(tmp_path / "s", pub, ledger_bytes(seller)).activate(key)
    assert verdict["ok"] is True
    assert verdict["code"] == "ok"
    assert verdict["trusted"] is True


def test_a_failed_verdict_always_carries_trusted_false(seller, tmp_path):
    """Every refusal must say ``trusted: False``, never leave it missing.

    ``status()`` reads ``verdict["trusted"]`` and the Settings card compares it
    to a boolean, so a missing key used to read as ``None`` - a revoked licence
    then looked "not exactly false" to a naive caller.
    """
    client, key = issue(seller)
    pub = public_key_text(seller)
    # The fetch reads the ledger when it is *called*, so the revocation below is
    # visible to the re-check (a captured snapshot would still say "active").
    store = LicenceVerifier(
        str(tmp_path / "s"),
        pub,
        LICENCE_LEDGER_URL,
        fetch=lambda url, timeout: (200, ledger_bytes(seller)),
        clock=clock_date,
        device=lambda: DEVICE,
    )
    store.activate(key)
    seller.revoke(client.id)

    verdict = store.refresh_online()
    assert verdict["ok"] is False
    assert verdict["code"] == "revoked"
    assert verdict["trusted"] is False


def test_revoking_on_the_seller_side_stops_the_customer(seller, tmp_path):
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    assert make_verifier(state, pub, ledger_bytes(seller)).activate(key)["ok"] is True

    # The seller revokes and republishes.
    seller.revoke(client.id, "chargeback")

    status = make_verifier(state, pub, ledger_bytes(seller)).status()
    assert status["trusted"] is False
    assert status["code"] == "revoked"
    assert status["activated"] is True  # the row stays visible for the reason
    assert "revoked" in status["reason"].lower()


def test_restoring_lets_the_customer_back_in(seller, tmp_path):
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    assert make_verifier(state, pub, ledger_bytes(seller)).activate(key)["ok"] is True
    seller.revoke(client.id)
    assert make_verifier(state, pub, ledger_bytes(seller)).status()["trusted"] is False
    seller.restore(client.id)
    assert make_verifier(state, pub, ledger_bytes(seller)).status()["trusted"] is True


def test_an_expired_entry_in_the_ledger_is_refused(seller, tmp_path):
    client, key = issue(seller)
    client.expires_at = "2020-05-05"
    result = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(seller)
    ).activate(key)
    assert result["ok"] is False
    assert result["code"] == "expired"


def test_a_forged_ledger_is_refused(seller, tmp_path):
    _, key = issue(seller)
    forged = ledger_document(seller)
    forged["payload"]["entries"][0]["status"] = "active"
    forged["payload"]["entries"][0]["name"] = "Hacker"
    forged["signature"] = "A" * 88  # wrong signature over the edited payload

    result = make_verifier(
        tmp_path / "s", public_key_text(seller), json.dumps(forged).encode()
    ).activate(key)
    assert result["ok"] is False
    assert result["code"] == "bad_ledger"


def test_a_network_failure_is_reported_as_offline(seller, tmp_path):
    _, key = issue(seller)
    result = make_verifier(
        tmp_path / "s", public_key_text(seller), ledger_bytes(seller), offline=True
    ).activate(key)
    assert result["ok"] is False
    assert result["code"] == "offline"
    assert result["offline"] is True


def test_an_http_error_is_not_called_offline(seller, tmp_path):
    """A 500 / bad JSON is a broken ledger, not an internet outage."""

    def fetch(url: str, timeout: float):
        return 500, b"<html>oops</html>"

    key = issue(seller)[1]
    verifier = LicenceVerifier(
        str(tmp_path / "s"),
        public_key_text(seller),
        LICENCE_LEDGER_URL,
        fetch=fetch,
        clock=clock_date,
        device=lambda: DEVICE,
    )
    result = verifier.activate(key)
    assert result["ok"] is False
    assert result["code"] == "ledger_unavailable"
    assert not result.get("offline")


def test_no_ledger_url_means_ask_for_a_file(seller, tmp_path):
    key = issue(seller)[1]
    verifier = LicenceVerifier(
        str(tmp_path / "s"),
        public_key_text(seller),
        "",
        clock=clock_date,
        device=lambda: DEVICE,
    )
    result = verifier.activate(key)
    assert result["ok"] is False
    assert result["code"] == "no_ledger"


# ---------------------------------------------------------------------------
# Offline policy
# ---------------------------------------------------------------------------


def test_a_key_only_activation_never_gets_the_offline_grace(seller, tmp_path):
    """A key activated online must stop when the ledger becomes unreachable.

    A short ``OC-`` key carries no signature, so the published ledger is the
    only proof it came from the seller.  Granting the offline grace window to
    such a record let a **revoked** key keep running for
    ``offline_grace_days`` after the revoke - and, worse, a key activated while
    the ledger was already a 404 was never checked at all: activate, kill the
    network, restart, the app opened.
    """
    _client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    activated = make_verifier(state, pub, ledger_bytes(seller)).activate(key)
    assert activated["ok"] is True

    unplugged = make_verifier(state, pub, ledger_bytes(seller), offline=True)
    status = unplugged.status()
    assert status["trusted"] is False
    assert status["code"] == "offline_unverified"

    # Reconnecting (the *Check again* button) brings it straight back.
    assert unplugged.status()["trusted"] is False
    assert make_verifier(state, pub, ledger_bytes(seller)).status()["trusted"] is True


def test_a_revoked_key_stays_revoked_after_the_ledger_goes_away(seller, tmp_path):
    """Revoke, let the app learn it, then cut the network: still refused."""
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"
    make_verifier(state, pub, ledger_bytes(seller)).activate(key)

    seller.revoke(client.id, "chargeback")
    revoked = make_verifier(state, pub, ledger_bytes(seller)).status()
    assert revoked["trusted"] is False
    assert revoked["code"] == "revoked"

    # Same PC, same stored record, but the ledger cannot be read any more.
    unplugged = make_verifier(state, pub, ledger_bytes(seller), offline=True)
    assert unplugged.status()["trusted"] is False


def test_a_signed_licence_cannot_duck_a_revocation_by_going_offline(
    seller, tmp_path
):
    """Unplugging the cable must not undo a revocation the app already saw.

    ``_judge`` remembers "revoked" in ``state/licence.json``.  A *signed*
    record is normally allowed the offline grace, so without reading that flag
    the customer could dodge a revocation by unplugging and relaunching.
    """
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"
    verifier = make_verifier(state, pub, ledger_bytes(seller))
    verifier.activate(key, record_for(seller, client))

    # Seen online and revoked while the customer was still connected.
    seller.revoke(client.id, "chargeback")
    seen = make_verifier(state, pub, ledger_bytes(seller))
    assert seen.status()["code"] == "revoked"
    assert seen.store.is_revoked_locally() is True

    # Now the cable comes out: the grace window must NOT reopen the door.
    unplugged = make_verifier(state, pub, ledger_bytes(seller), offline=True)
    status = unplugged.status()
    assert status["trusted"] is False
    assert status["code"] == "revoked"
    assert status["online"] == "revoked"

    # The seller restoring the licence and one reachable check clears it.
    seller.restore(client.id)
    assert make_verifier(state, pub, ledger_bytes(seller)).status()["trusted"] is True


def test_a_missing_ledger_is_not_an_internet_outage(seller, tmp_path):
    """A 404 says "nothing published yet" - it must never read as offline.

    ``urllib`` raises ``HTTPError`` for every non-2xx answer.  While that
    exception escaped :func:`licence.remote._default_fetch`, a **nonexistent**
    ledger was reported as ``offline: True``, so the verifier took the
    grace path and trusted an unverifiable licence.  This is the exact shape of
    the reported bug: revoke a key, restart, the app still opens.
    """
    from licence.remote import fetch_document

    def not_found(url: str, timeout: float):
        return 404, b"404: Not Found"

    result = fetch_document(LICENCE_LEDGER_URL, fetch=not_found)
    assert result["ok"] is False
    assert result["offline"] is False
    assert "has been published yet" in result["error"]


def test_a_real_http_error_keeps_its_offline_flag_false():
    """The same distinction for a 500 - an answer, not an outage."""
    from licence.remote import fetch_document

    result = fetch_document(LICENCE_LEDGER_URL, fetch=lambda u, t: (500, b"oops"))
    assert result["ok"] is False
    assert result["offline"] is False

    # A genuine network failure *is* offline.
    def boom(url: str, timeout: float):
        raise OSError("no route to host")

    result = fetch_document(LICENCE_LEDGER_URL, fetch=boom)
    assert result["ok"] is False
    assert result["offline"] is True


def test_a_404_ledger_cannot_open_a_key_activated_pc(seller, tmp_path):
    """End to end: the reported symptom, now refused."""
    _client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    def not_found(url: str, timeout: float):
        return 404, b"404: Not Found"

    # Activate while the ledger happens to be readable...
    make_verifier(state, pub, ledger_bytes(seller)).activate(key)
    # ...then the seller deletes / never publishes it.
    verifier = LicenceVerifier(
        str(state),
        pub,
        LICENCE_LEDGER_URL,
        fetch=not_found,
        clock=clock_date,
        device=lambda: DEVICE,
    )
    status = verifier.status()
    assert status["trusted"] is False
    assert status["code"] == "offline_unverified"


def test_offline_grace_keeps_a_signed_licence_running(seller, tmp_path):
    """A *signed* record is the seller's own statement: it may run offline.

    This is the difference the key-only path must not have: the signature is
    what makes the grace window safe.
    """
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    # Activate while online, then take the network away.
    make_verifier(state, pub).activate(key, record_for(seller, client))
    offline = make_verifier(state, pub, ledger_bytes(seller), offline=True)

    status = offline.status()
    assert status["trusted"] is True
    assert status.get("warn"), "an offline run must say so"


def test_require_online_fails_closed(seller, tmp_path):
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    make_verifier(state, pub).activate(key, record_for(seller, client))

    strict = make_verifier(
        state, pub, ledger_bytes(seller), offline=True, require_online=True
    )
    status = strict.status()
    assert status["trusted"] is False
    # ``offline_required`` is the fail-closed verdict (``offline`` is what an
    # *activation* attempt reports when it cannot reach the ledger at all).
    assert status["code"] == "offline_required"


def test_zero_grace_days_fails_closed_too(seller, tmp_path):
    """``offline_grace_days`` only covers a licence that has run out."""
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    make_verifier(state, pub).activate(key, record_for(seller, client))

    # The term ends on 2027-11-09; look at the PC from 2030 with no network.
    later = date(2030, 1, 1)
    strict = make_verifier(
        state,
        pub,
        ledger_bytes(seller),
        offline=True,
        offline_grace_days=0,
        today=later,
    )
    assert strict.status()["trusted"] is False
    assert strict.status()["code"] == "expired"


def test_grace_days_cover_a_past_due_licence_offline(seller, tmp_path):
    """An extended-on-the-seller-side licence still runs for a few days."""
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    make_verifier(state, pub).activate(key, record_for(seller, client))

    # Five days past the term, offline, with the shipped 7-day grace.
    five_days_late = date(2027, 11, 14)
    lenient = make_verifier(
        state, pub, ledger_bytes(seller), offline=True, today=five_days_late
    )
    status = lenient.status()
    assert status["trusted"] is True
    assert status.get("warn"), "running past the term offline must warn"
    assert status["days_left"] < 0

    # Nine days past it: beyond the grace, so the app stops.
    nine_days_late = date(2027, 11, 18)
    overdue = make_verifier(
        state, pub, ledger_bytes(seller), offline=True, today=nine_days_late
    )
    assert overdue.status()["trusted"] is False


# ---------------------------------------------------------------------------
# Deactivation / "one device" promise
# ---------------------------------------------------------------------------


def test_deactivate_forgets_the_licence(seller, tmp_path):
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    verifier = make_verifier(state, pub)
    verifier.activate(key, record_for(seller, client))
    assert verifier.status()["trusted"] is True

    verifier.deactivate()
    assert not (state / "licence.json").exists()
    assert verifier.status()["activated"] is False


def test_activating_twice_keeps_one_record(seller, tmp_path):
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    verifier = make_verifier(state, pub)
    verifier.activate(key, record_for(seller, client))
    first = json.loads((state / "licence.json").read_text(encoding="utf-8"))
    verifier.activate(key, record_for(seller, client))
    second = json.loads((state / "licence.json").read_text(encoding="utf-8"))

    assert first["activated_at"] == second["activated_at"]
    assert second["record"]["payload"]["key"] == key


def test_store_survives_a_corrupt_file(tmp_path):
    state = tmp_path / "s"
    state.mkdir()
    (state / "licence.json").write_text("{not json", encoding="utf-8")
    assert LicenceStore(str(state)).load() == {}


# ---------------------------------------------------------------------------
# Config wiring
# ---------------------------------------------------------------------------


def test_verifier_from_config_reads_the_licence_block(seller, tmp_path):
    pub = public_key_text(seller)
    cfg = {
        "licence": {
            "public_key": pub,
            "ledger_url": "https://example.invalid/list.json",
            "require_online": True,
            "offline_grace_days": 3,
        }
    }
    verifier = verifier_from_config(cfg, str(tmp_path / "s"))
    assert verifier.public_key_configured is True
    assert verifier.ledger_url == "https://example.invalid/list.json"
    assert verifier.require_online is True
    assert verifier.offline_grace_days == 3


def test_verifier_from_config_tolerates_an_empty_block(tmp_path, monkeypatch):
    """An empty ``licence:`` block must fall back, not crash.

    The shipped build *does* embed a key now, so this pins the fallback by
    blanking the module constant rather than by asserting that no key was
    ever pasted in - otherwise embedding one (the whole point) breaks the
    test.
    """
    import licence as licence_pkg

    monkeypatch.setattr(licence_pkg, "LICENCE_PUBLIC_KEY", "")
    verifier = verifier_from_config({}, str(tmp_path / "s"))
    # No public key configured: it must stay honest and usable rather than
    # crash the window.
    assert verifier.public_key_configured is False
    status = verifier.status(check_online=False)
    assert status["configured"] is False


def test_an_unconfigured_build_still_opens(tmp_path):
    """Before the first release embeds a key, the app must not lock out."""
    verifier = make_verifier(tmp_path / "s", "")
    status = verifier.status(check_online=False)
    assert status["configured"] is False
    # Nothing can be verified, so the honest answer is "trusted, but warned":
    # a dev checkout must open, and a seller must see the warning in the log.
    assert status["trusted"] is True
    assert status["code"] == "unconfigured"
    assert status["warn"] is True
    assert "not enforced" in status["reason"].lower()

    # And it stays that way even when the online check runs.
    assert verifier.status()["trusted"] is True


# ---------------------------------------------------------------------------
# Summary line
# ---------------------------------------------------------------------------


def test_summary_names_the_customer_and_the_days_left(seller, tmp_path):
    client, key = issue(seller)
    verifier = make_verifier(tmp_path / "s", public_key_text(seller))
    verifier.activate(key, record_for(seller, client))

    text = licence_summary(verifier.status())
    assert "Priya Sharma" in text
    assert "day" in text.lower()


def test_summary_is_quiet_when_not_activated(tmp_path):
    text = licence_summary(make_verifier(tmp_path / "s", "").status())
    assert text
    assert "licen" in text.lower()


# ---------------------------------------------------------------------------
# Seller side: the ledger the app consumes
# ---------------------------------------------------------------------------


def test_publish_writes_a_ledger_the_app_accepts(seller, tmp_path):
    client, key = issue(seller, "Deepa Nair", plan="yearly")
    out = tmp_path / "licenses.json"
    seller.publish_ledger(out)

    document = json.loads(out.read_text(encoding="utf-8"))
    ok, reason, entries = cust_crypto.verify_ledger(
        cust_crypto.decode_public_key(public_key_text(seller)), document
    )
    assert ok, reason
    assert len(entries) == 1
    entry = entries[cust_crypto.hash_key(key)]
    assert entry["name"] == "Deepa Nair"
    assert entry["plan"] == "yearly"
    assert entry["status"] == "active"
    assert entry["client_id"] == client.id


def test_published_ledger_never_carries_a_plain_key(seller, tmp_path):
    _, key = issue(seller)
    out = tmp_path / "licenses.json"
    seller.publish_ledger(out)

    raw = out.read_text(encoding="utf-8")
    assert key not in raw
    assert key.replace("-", "") not in raw
    # Only the hash is there.
    assert cust_crypto.hash_key(key) in raw


def test_published_ledger_handles_a_non_ascii_name(seller, tmp_path):
    """Devanagari / Tamil names must not explode the ascii key writer."""
    issue(seller, "प्रिया शर्मा")
    out = tmp_path / "licenses.json"
    seller.publish_ledger(out)
    assert "प्रिया शर्मा" in out.read_text(encoding="utf-8")


def test_ledger_skips_clients_without_a_key(seller, tmp_path):
    """``add_client(with_key=False)`` makes a record the ledger must ignore."""
    issue(seller)
    seller.add_client("No Key Yet", plan="monthly", with_key=False)
    entries = seller.ledger_entries()
    assert len(entries) == 1
    assert entries[0]["name"] == "Priya Sharma"


def test_ledger_uses_the_derived_status(seller, tmp_path):
    a, _ = issue(seller, "Active Person")
    b, _ = issue(seller, "Revoked Person")
    seller.revoke(b.id)
    statuses = {row["name"]: row["status"] for row in seller.ledger_entries()}
    assert statuses["Active Person"] == "active"
    assert statuses["Revoked Person"] == "revoked"


# ---------------------------------------------------------------------------
# The promise the user asked for: log in ONCE per device
# ---------------------------------------------------------------------------


def test_a_second_launch_never_asks_for_the_key_again(seller, tmp_path):
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    make_verifier(state, pub).activate(key, record_for(seller, client))

    # Launch 1, 2 and 3 all start with an empty key input: the stored record
    # alone must be enough.
    for _ in range(3):
        status = make_verifier(state, pub, ledger_bytes(seller)).status()
        assert status["trusted"] is True
        assert status["activated"] is True


def test_the_online_answer_is_cached_for_the_ui(seller, tmp_path):
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    make_verifier(state, pub, ledger_bytes(seller)).activate(key)

    stored = LicenceStore(str(state))
    assert stored.online_status() in (ONLINE_OK, ONLINE_EXPIRED, ONLINE_REVOKED, "")


def test_refresh_online_forces_a_new_fetch(seller, tmp_path):
    client, key = issue(seller)
    pub = public_key_text(seller)
    state = tmp_path / "s"

    calls = {"n": 0}

    def fetch(url: str, timeout: float):
        calls["n"] += 1
        return 200, ledger_bytes(seller)

    verifier = LicenceVerifier(
        str(state),
        pub,
        LICENCE_LEDGER_URL,
        fetch=fetch,
        clock=clock_date,
        device=lambda: DEVICE,
    )
    verifier.activate(key)
    first = calls["n"]
    verifier.refresh_online()
    assert calls["n"] > first
