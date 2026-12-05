"""
tests/test_licence_gate_hardening.py
====================================

The legacy licence gate has to **bite** - the bugs this pins
-------------------------------------------------------------

* ``LicenceVerifier._activate_with_record`` wrote the record to
  ``state/licence.json`` (which also clears the cached ``revoked`` flag) and
  *then* asked the ledger.  A refusal therefore still overwrote the local
  state: a signed file this PC may not use replaced a good activation, and a
  revocation the app had already seen was silently forgotten by a failed
  retry.  The ledger verdict now comes **first** and a refusal writes nothing.
* ``_judge`` never compared the signed expiry with today.  A stale ledger row
  (older than the signed file) was accepted as "local term is newer" even when
  that newer term had already run out.
* ``status(check_online=False)`` trusted *any* expired licence: the
  ``offline_grace_days`` window was never applied, so an offline PC ran a
  licence years past its term.  It is now capped, and a later term the last
  online check remembered (``online_expires_at``) extends the window.

The fixtures mirror ``tests/test_licence.py``: a throwaway seller keypair,
signed ledgers built from it, and a verifier whose network is a fake.  No
network, no real clock, no real machine id.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import pytest

from keymaker import crypto as seller_crypto
from keymaker.store import ClientStore
from licence import LICENCE_LEDGER_URL
from licence.store import ONLINE_OK, LicenceStore
from licence.verifier import LicenceVerifier

#: A fixed "today" so expiry stays deterministic forever.
TODAY = date(2026, 11, 9)
NOW = datetime(2026, 11, 9, 12, 0, 0)

#: The machine these tests run on, and the one a seller may bind a key to.
DEVICE = "d_0123456789abcdef"
OTHER_DEVICE = "d_fedcba9876543210"


def clock_dt() -> datetime:
    return NOW


# ---------------------------------------------------------------------------
# Helpers (the seller's side, and a verifier with a fake network)
# ---------------------------------------------------------------------------
@pytest.fixture()
def seller(tmp_path: Path) -> ClientStore:
    """A KeyMaker store with a throwaway keypair (the seller's side)."""
    return ClientStore(tmp_path / "keymaker", clock=clock_dt, create_keypair=True)


def public_key_text(store: ClientStore) -> str:
    """The base64 public key as the app embeds it (last non-blank line)."""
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


def ledger_from_entries(store: ClientStore, entries) -> bytes:
    """A genuinely signed ledger over hand-built rows.

    Lets a test publish a row shape ``ClientStore`` would not produce itself
    (an *active* row whose date already passed, a lifetime row over a dated
    signed file) while keeping the document signature valid - exactly what a
    stale or hand-tuned publish can look like to the customer.
    """
    payload = seller_crypto.ledger_payload(entries, generated_at=NOW.isoformat())
    return json.dumps(seller_crypto.sign_ledger(store.private_key, payload)).encode(
        "utf-8"
    )


def entry_for(
    client,
    *,
    status: str = "active",
    plan: Optional[str] = None,
    expires_at: Optional[str] = None,
    device_id: Optional[str] = None,
) -> dict:
    """One ledger row for ``client`` with fields a test may override."""
    return seller_crypto.ledger_entry(
        key_hash=client.key_hash,
        client_id=client.id,
        name=client.name,
        plan=client.plan if plan is None else plan,
        status=status,
        issued_at=client.created_at,
        expires_at=client.expires_at if expires_at is None else expires_at,
        device_id=client.device_id if device_id is None else device_id,
    )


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
    """Add a client and issue its first key; ``(client, key)``."""
    return seller.add_client(name, plan=plan, contact="9000000000")


def record_for(seller: ClientStore, client) -> dict:
    """The signed licence file the seller would send for ``client``."""
    return seller.license_record(client.id)


# ---------------------------------------------------------------------------
# T1-T4: a ledger refusal during activation must not write local state
# ---------------------------------------------------------------------------
def test_t1_not_listed_refusal_leaves_no_licence_file(seller, tmp_path):
    """A signed file whose key left the ledger must not claim the machine."""
    client, key = issue(seller)
    record = record_for(seller, client)          # the file is perfectly signed...
    seller.delete(client.id)                     # ...but the key was reissued
    issue(seller, "Somebody Else")               # the published list is genuine

    state = tmp_path / "s"
    result = make_verifier(
        state, public_key_text(seller), ledger_bytes(seller)
    ).activate(key, record)

    assert result["ok"] is False
    assert result["code"] == "not_listed"
    assert not (state / "licence.json").exists()


def test_t2_wrong_device_refusal_keeps_the_revoked_cache_intact(seller, tmp_path):
    """A failed retry must not forget a revocation the app already saw."""
    state = tmp_path / "s"
    pub = public_key_text(seller)

    # An activation that is later revoked, so the cache holds revoked = True.
    revoked_client, revoked_key = issue(seller, "Revoked Person")
    make_verifier(state, pub, ledger_bytes(seller)).activate(
        revoked_key, record_for(seller, revoked_client)
    )
    seller.revoke(revoked_client.id, "chargeback")
    assert make_verifier(state, pub, ledger_bytes(seller)).status()["code"] == "revoked"

    path = state / "licence.json"
    before = path.read_bytes()
    assert LicenceStore(str(state)).is_revoked_locally() is True

    # A second signed file whose ledger row is bound to another PC.  The file
    # itself is unbound, so only the ledger can refuse it.
    other_client, other_key = issue(seller, "Other Person")
    other_record = record_for(seller, other_client)   # signed while unbound
    seller.bind_device(other_client.id, OTHER_DEVICE)

    result = make_verifier(state, pub, ledger_bytes(seller)).activate(
        other_key, other_record
    )

    assert result["ok"] is False
    assert result["code"] == "wrong_device"
    assert path.read_bytes() == before               # byte-identical
    assert LicenceStore(str(state)).is_revoked_locally() is True


def test_t3_expired_ledger_refusal_leaves_no_licence_file(seller, tmp_path):
    """A still-valid signed file is refused when the ledger says expired."""
    client, key = issue(seller)
    record = record_for(seller, client)         # signed expiry is still future
    client.expires_at = "2020-01-01"            # seller-side term now past
    seller.save()

    state = tmp_path / "s"
    result = make_verifier(
        state, public_key_text(seller), ledger_bytes(seller)
    ).activate(key, record)

    assert result["ok"] is False
    assert result["code"] == "expired"
    assert not (state / "licence.json").exists()


def test_t4_wrong_device_refusal_leaves_no_licence_file(seller, tmp_path):
    """A key bound to another PC is refused and nothing is written."""
    client, key = issue(seller)
    record = record_for(seller, client)
    seller.bind_device(client.id, OTHER_DEVICE)

    state = tmp_path / "s"
    result = make_verifier(
        state, public_key_text(seller), ledger_bytes(seller)
    ).activate(key, record)

    assert result["ok"] is False
    assert result["code"] == "wrong_device"
    assert not (state / "licence.json").exists()


# ---------------------------------------------------------------------------
# T5-T6: a passing activation judges the candidate record and remembers it
# ---------------------------------------------------------------------------
def test_t5_activation_judges_the_candidate_record(seller, tmp_path):
    """Signed 2028 vs a 2026 ledger date: the candidate is judged, and wins."""
    client, key = issue(seller)
    client.expires_at = "2028-01-01"
    seller.save()
    record = record_for(seller, client)            # the file being supplied
    client.expires_at = "2026-12-31"               # the (older) ledger row
    seller.save()

    state = tmp_path / "s"
    verifier = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    result = verifier.activate(key, record)

    assert result["ok"] is True, result
    # The later (signed) term is what the online answer remembered.
    assert verifier.store.online_expires_at() == "2028-01-01"


def test_t6_successful_signed_activation_records_online_ok(seller, tmp_path):
    """A good signed activation still records ONLINE_OK + verified_online."""
    client, key = issue(seller)
    state = tmp_path / "s"

    verifier = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    assert verifier.activate(key, record_for(seller, client))["ok"] is True

    stored = LicenceStore(str(state))
    assert stored.online_status() == ONLINE_OK
    assert stored.load().get("verified_online") is True
    assert stored.online_expires_at()          # the effective term is remembered


# ---------------------------------------------------------------------------
# T7-T10: the online judge compares the effective expiry with today
# ---------------------------------------------------------------------------
def test_t7_online_judge_refuses_a_ledger_date_the_signed_cannot_outrun(
    seller, tmp_path
):
    """The signed term is newer than the ledger - but both have run out."""
    client, key = issue(seller)
    client.expires_at = "2026-06-01"               # signed term, already past
    seller.save()
    record = record_for(seller, client)
    # A stale publish: the row still says active but its date is older.
    ledger = ledger_from_entries(
        seller, [entry_for(client, status="active", expires_at="2026-01-01")]
    )

    verifier = make_verifier(tmp_path / "s", public_key_text(seller), ledger)
    verifier.store.activate(record, DEVICE)
    verdict = verifier.refresh_online()

    assert verdict["ok"] is False
    assert verdict["code"] == "expired"
    assert "2026-06-01" in verdict["reason"]


def test_t8_online_judge_refuses_when_ledger_has_no_date_and_signed_is_past(
    seller, tmp_path
):
    """No ledger date means the signed date is the term - and it is past."""
    client, key = issue(seller)
    client.expires_at = "2026-06-01"
    seller.save()
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller,
        [entry_for(client, status="active", plan="yearly", expires_at="")],
    )

    verifier = make_verifier(tmp_path / "s", public_key_text(seller), ledger)
    verifier.store.activate(record, DEVICE)
    verdict = verifier.refresh_online()

    assert verdict["ok"] is False
    assert verdict["code"] == "expired"
    assert "2026-06-01" in verdict["reason"]


def test_t9_a_lifetime_ledger_row_overrides_a_signed_term(seller, tmp_path):
    """``plan='lifetime'`` on the ledger means no expiry, even over a dated file."""
    client, key = issue(seller)
    client.expires_at = "2020-01-01"               # a term that already ran out
    seller.save()
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller, [entry_for(client, status="active", plan="lifetime", expires_at="")]
    )

    verifier = make_verifier(tmp_path / "s", public_key_text(seller), ledger)
    verifier.store.activate(record, DEVICE)
    verdict = verifier.refresh_online()

    assert verdict["ok"] is True, verdict
    assert verdict["expires_at"] == ""


def test_t9_a_lifetime_signed_record_stays_valid(seller, tmp_path):
    """A lifetime signed file (no expiry) is valid online as well."""
    client, key = issue(seller, plan="lifetime")
    assert client.expires_at == ""
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller, [entry_for(client, status="active", plan="lifetime", expires_at="")]
    )

    state = tmp_path / "s"
    verifier = make_verifier(state, public_key_text(seller), ledger)
    assert verifier.activate(key, record)["ok"] is True
    assert verifier.status()["trusted"] is True


def test_t10_online_ledger_extension_is_accepted(seller, tmp_path):
    """Signed past, ledger future: the seller extended the key online."""
    client, key = issue(seller)
    client.expires_at = "2026-06-01"               # the signed term, past
    seller.save()
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller, [entry_for(client, status="active", expires_at="2027-06-01")]
    )

    verifier = make_verifier(tmp_path / "s", public_key_text(seller), ledger)
    verifier.store.activate(record, DEVICE)
    verdict = verifier.refresh_online()

    assert verdict["ok"] is True, verdict
    assert verdict["expires_at"] == "2027-06-01"
    assert verifier.store.online_expires_at() == "2027-06-01"


# ---------------------------------------------------------------------------
# T11-T14: the offline gate respects offline_grace_days
# ---------------------------------------------------------------------------
def test_t11_offline_beyond_grace_is_refused(seller, tmp_path):
    """Eight days past the term, offline, with a 7-day grace: refused."""
    client, key = issue(seller)
    client.expires_at = "2026-11-01"               # 8 days before TODAY
    seller.save()
    state = tmp_path / "s"

    make_verifier(state, public_key_text(seller)).store.activate(
        record_for(seller, client), DEVICE
    )
    offline = make_verifier(state, public_key_text(seller), offline=True)
    status = offline.status(check_online=False)

    assert status["trusted"] is False
    assert status["code"] == "expired"
    assert "days ago" in status["reason"]
    assert "warn" not in status


def test_t12_offline_within_grace_is_trusted_with_a_warning(seller, tmp_path):
    """Four days past the term, offline: still runs, with a warning."""
    client, key = issue(seller)
    client.expires_at = "2026-11-05"               # 4 days before TODAY
    seller.save()
    state = tmp_path / "s"

    make_verifier(state, public_key_text(seller)).store.activate(
        record_for(seller, client), DEVICE
    )
    offline = make_verifier(state, public_key_text(seller), offline=True)
    status = offline.status(check_online=False)

    assert status["trusted"] is True
    assert status["code"] == "expired_grace"
    assert status["warn"] is True


def test_t13_offline_gate_keeps_an_extended_licence_running(seller, tmp_path):
    """One online check remembers the later term; the offline gate honours it."""
    client, key = issue(seller)
    client.expires_at = "2026-06-01"               # signed term, past
    seller.save()
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller, [entry_for(client, status="active", expires_at="2027-06-01")]
    )
    state = tmp_path / "s"

    online = make_verifier(state, public_key_text(seller), ledger)
    online.store.activate(record, DEVICE)
    assert online.refresh_online()["ok"] is True
    assert online.store.online_expires_at() == "2027-06-01"

    offline = make_verifier(state, public_key_text(seller), offline=True)
    status = offline.status(check_online=False)

    assert status["trusted"] is True
    assert status["code"] == "expired_grace"
    assert status["warn"] is True


def test_t14_a_lifetime_record_is_trusted_offline(seller, tmp_path):
    """A lifetime licence (no expiry) never trips the offline expiry gate."""
    client, key = issue(seller, plan="lifetime")
    state = tmp_path / "s"

    make_verifier(state, public_key_text(seller)).store.activate(
        record_for(seller, client), DEVICE
    )
    offline = make_verifier(state, public_key_text(seller), offline=True)
    status = offline.status(check_online=False)

    assert status["trusted"] is True
    assert status["code"] == "valid"


# ---------------------------------------------------------------------------
# T15: a non-success online answer must not clear a local revocation
# ---------------------------------------------------------------------------
def test_t15_expired_answer_keeps_local_revocation(seller, tmp_path):
    """A revoked row that later reports ``expired`` must stay revoked locally."""
    client, key = issue(seller)
    record = record_for(seller, client)
    state = tmp_path / "s"

    verifier = make_verifier(state, public_key_text(seller), ledger_bytes(seller))
    assert verifier.activate(key, record)["ok"] is True

    # The seller revokes it; one online check records the revocation on disk.
    seller.revoke(client.id, "chargeback")
    assert (
        make_verifier(state, public_key_text(seller), ledger_bytes(seller)).status()[
            "code"
        ]
        == "revoked"
    )
    store = LicenceStore(str(state))
    assert store.is_revoked_locally() is True

    # A later publish reports the same key as merely *expired*, not revoked.
    # The local revocation marker must survive that answer.
    ledger = ledger_from_entries(
        seller, [entry_for(client, status="expired", expires_at="2026-01-01")]
    )
    verifier2 = make_verifier(state, public_key_text(seller), ledger)
    status = verifier2.status()

    assert status["trusted"] is False
    assert status["code"] == "expired"
    assert verifier2.store.is_revoked_locally() is True

    # Pulling the network must still refuse: the revocation is remembered, so
    # an offline start cannot fall back to the grace window.
    offline = make_verifier(state, public_key_text(seller), offline=True)
    assert offline.status()["code"] == "revoked"


# ---------------------------------------------------------------------------
# T16-T17: a lifetime online grant is remembered (and never capped by a stale
# earlier extension)
# ---------------------------------------------------------------------------
def test_t16_lifetime_online_grant_is_remembered_offline(seller, tmp_path):
    """A dated file confirmed lifetime online runs offline far past its date."""
    client, key = issue(seller)
    client.expires_at = "2026-06-01"               # a dated, already-past file
    seller.save()
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller, [entry_for(client, status="active", plan="lifetime", expires_at="")]
    )
    state = tmp_path / "s"

    online = make_verifier(state, public_key_text(seller), ledger)
    online.store.activate(record, DEVICE)
    assert online.refresh_online()["ok"] is True
    # A blank effective term is stored as the lifetime sentinel.
    assert online.store.online_expires_at() == "lifetime"

    # Long after the signed date has run out, the lifetime grant still holds.
    offline = make_verifier(
        state, public_key_text(seller), offline=True, today=date(2030, 1, 1)
    )
    status = offline.status(check_online=False)

    assert status["trusted"] is True, status


def test_t17_lifetime_grant_overwrites_a_stale_extension(seller, tmp_path):
    """A stale earlier extension must be replaced by the lifetime grant."""
    client, key = issue(seller)
    client.expires_at = "2026-06-01"
    seller.save()
    record = record_for(seller, client)
    state = tmp_path / "s"

    store = LicenceStore(str(state))
    store.activate(record, DEVICE)
    # Pretend an earlier online check remembered a short extension.
    store.set_online(ONLINE_OK, "checked online", "2027-01-01")
    assert store.online_expires_at() == "2027-01-01"

    ledger = ledger_from_entries(
        seller, [entry_for(client, status="active", plan="lifetime", expires_at="")]
    )
    online = make_verifier(state, public_key_text(seller), ledger)
    assert online.refresh_online()["ok"] is True

    # The stale extension is gone; the term is now a lifetime grant.
    assert online.store.online_expires_at() == "lifetime"


# ---------------------------------------------------------------------------
# T18-T19: the offline grace boundary is exact
# ---------------------------------------------------------------------------
def test_t18_offline_grace_boundary_seven_days_is_still_trusted(seller, tmp_path):
    """Exactly ``offline_grace_days`` (7) past the term is the last trusted day."""
    client, key = issue(seller)
    client.expires_at = "2026-11-02"               # exactly 7 days before TODAY
    seller.save()
    state = tmp_path / "s"

    make_verifier(state, public_key_text(seller)).store.activate(
        record_for(seller, client), DEVICE
    )
    offline = make_verifier(state, public_key_text(seller), offline=True)
    status = offline.status(check_online=False)

    assert status["trusted"] is True
    assert status["code"] == "expired_grace"


def test_t19_offline_grace_boundary_eight_days_is_refused(seller, tmp_path):
    """One day past the grace window (8) is refused."""
    client, key = issue(seller)
    client.expires_at = "2026-11-01"               # exactly 8 days before TODAY
    seller.save()
    state = tmp_path / "s"

    make_verifier(state, public_key_text(seller)).store.activate(
        record_for(seller, client), DEVICE
    )
    offline = make_verifier(state, public_key_text(seller), offline=True)
    status = offline.status(check_online=False)

    assert status["trusted"] is False
    assert status["code"] == "expired"


# ---------------------------------------------------------------------------
# T20-T22: the cached online answer belongs to the record it was learned for
# ---------------------------------------------------------------------------
def test_a_stale_lifetime_sentinel_is_cleared_by_a_new_activation(seller, tmp_path):
    """A previous licence's ``"lifetime"`` term must not survive activation.

    The reported hole: ``online_expires_at="lifetime"`` was left in the store by
    an earlier (lifetime) licence.  A later, *dated* activation kept it, so
    ``_local_expiry`` answered "nothing expires" and the dated licence ran
    offline forever.  ``store.activate`` now drops the whole cached answer -
    but only when the record it is given is a different one, which is exactly
    what a new licence is.
    """
    old_client, old_key = issue(seller, "Old Licence", plan="lifetime")
    old_record = record_for(seller, old_client)    # a lifetime file, no expiry
    state = tmp_path / "s"

    # Pre-seed the store with the old licence's cached lifetime answer.
    seed = LicenceStore(str(state))
    seed.activate(old_record, DEVICE)
    seed.set_online(ONLINE_OK, "checked online", "")
    assert seed.online_expires_at() == "lifetime"

    # A *different*, dated licence replaces it while the ledger is unreachable.
    client, key = issue(seller)
    client.expires_at = "2026-12-31"               # a dated file, future at TODAY
    seller.save()
    record = record_for(seller, client)
    assert record != old_record

    offline = make_verifier(state, public_key_text(seller), offline=True)
    assert offline.activate(key, record)["ok"] is True

    stored = LicenceStore(str(state))
    assert stored.online_expires_at() == ""        # the sentinel is gone
    assert stored.online_status() == ""            # and so is the cached answer

    # Far past the signed date + grace the licence is refused - it is dated,
    # not lifetime.
    later = make_verifier(
        state, public_key_text(seller), offline=True, today=date(2030, 1, 1)
    )
    status = later.status(check_online=False)

    assert status["trusted"] is False
    assert status["code"] == "expired"


@pytest.mark.parametrize(
    "ledger_expires, ledger_plan, expected",
    [
        ("2027-06-01", None, "2027-06-01"),        # the seller extended the key
        ("", "lifetime", "lifetime"),              # the seller made it lifetime
    ],
)
def test_offline_online_status_uses_the_remembered_extension(
    seller, tmp_path, ledger_expires, ledger_plan, expected
):
    """A startup ``status()`` that falls back offline honours the remembered term.

    Signed expiry is already past; one online ``status()`` confirms the later
    term (or a lifetime grant), then the same startup path with the fetcher
    failing must stay trusted - ``_offline_policy`` reads the *local* expiry,
    not the signed date alone.
    """
    client, key = issue(seller)
    client.expires_at = "2026-06-01"               # signed term, already past
    seller.save()
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller,
        [
            entry_for(
                client,
                status="active",
                plan=ledger_plan,
                expires_at=ledger_expires,
            )
        ],
    )
    state = tmp_path / "s"

    online = make_verifier(state, public_key_text(seller), ledger)
    online.store.activate(record, DEVICE)
    assert online.status()["trusted"] is True
    assert online.store.online_expires_at() == expected

    # The startup path again, now with the fetcher failing: still trusted.
    offline = make_verifier(state, public_key_text(seller), offline=True)
    status = offline.status()

    assert status["trusted"] is True, status
    assert status["code"] != "expired"


# ---------------------------------------------------------------------------
# T23-T24: re-applying the *same* record keeps the grant; a different one does
# not inherit it
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "ledger_expires, ledger_plan, expected",
    [
        ("2027-06-01", None, "2027-06-01"),        # the seller extended the key
        ("", "lifetime", "lifetime"),              # the seller made it lifetime
    ],
)
def test_reactivating_the_same_record_offline_keeps_the_remembered_extension(
    seller, tmp_path, ledger_expires, ledger_plan, expected
):
    """Re-applying the file the customer already has must not drop the grant.

    An offline retry of the *same* signed record used to clear the cached
    online answer, so a licence the seller extended (or made lifetime) online
    fell back to its signed term and locked out once the grace window ran out.
    ``store.activate`` now only drops the answer when the record really changed.
    """
    client, key = issue(seller)
    client.expires_at = "2026-12-01"               # signed term, still future
    seller.save()
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller,
        [
            entry_for(
                client,
                status="active",
                plan=ledger_plan,
                expires_at=ledger_expires,
            )
        ],
    )
    state = tmp_path / "s"

    online = make_verifier(state, public_key_text(seller), ledger)
    assert online.activate(key, record)["ok"] is True
    assert online.store.online_expires_at() == expected

    # The customer pastes the very same file again - this time with no network.
    offline = make_verifier(state, public_key_text(seller), offline=True)
    again = offline.activate(key, record)
    assert again["ok"] is True, again

    stored = LicenceStore(str(state))
    assert stored.online_expires_at() == expected
    assert stored.online_status() == ONLINE_OK

    # Past the signed term the remembered grant still keeps the licence alive.
    later = make_verifier(
        state, public_key_text(seller), offline=True, today=date(2027, 1, 1)
    )
    status = later.status(check_online=False)
    assert status["trusted"] is True, status
    assert status["code"] != "expired"


def test_activating_a_different_record_clears_the_remembered_extension(
    seller, tmp_path
):
    """A genuinely new record must not inherit the previous one's online term."""
    client, key = issue(seller)
    client.expires_at = "2026-12-01"
    seller.save()
    record = record_for(seller, client)
    ledger = ledger_from_entries(
        seller, [entry_for(client, status="active", expires_at="2027-06-01")]
    )
    state = tmp_path / "s"

    online = make_verifier(state, public_key_text(seller), ledger)
    assert online.activate(key, record)["ok"] is True
    assert online.store.online_expires_at() == "2027-06-01"

    # The seller re-issues the same key with a new term: the file changed.
    client.expires_at = "2026-12-31"
    seller.save()
    reissued = record_for(seller, client)
    assert reissued != record

    offline = make_verifier(state, public_key_text(seller), offline=True)
    assert offline.activate(key, reissued)["ok"] is True

    stored = LicenceStore(str(state))
    assert stored.online_expires_at() == ""        # the old extension is gone
    assert stored.online_status() == ""            # and so is the cached answer
    assert stored.load().get("verified_online") is not True


def test_expiry_today_is_still_valid_offline(seller, tmp_path):
    """A licence that expires *today* has not expired yet, even offline."""
    client, key = issue(seller)
    client.expires_at = TODAY.isoformat()          # expires today
    seller.save()
    state = tmp_path / "s"

    make_verifier(state, public_key_text(seller)).store.activate(
        record_for(seller, client), DEVICE
    )
    offline = make_verifier(state, public_key_text(seller), offline=True)
    status = offline.status(check_online=False)

    assert status["trusted"] is True
    assert status["code"] == "valid"
