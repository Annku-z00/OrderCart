"""
tests/test_msguard_licensing.py
===============================

The customer half of the strict licence system: ``msguard`` + ``client_guard``.

What is pinned here
-------------------
* **Two signatures.**  A published ledger carries a document signature and one
  row signature per licence; editing ``expiry`` / ``status`` / ``pc_id`` in the
  file (or deleting a row) invalidates it.  The published file never contains a
  working key - only ``key_hash`` + ``key_hint``.
* **One key, one PC.**  ``activate()`` is all-or-nothing: a bad key, a key bound
  to another PC, an unbound key, a revoked row or an expired row leaves **no**
  record behind, so a mistyped key can never half-activate a machine.
* **Offline is not a licence problem.**  A network failure falls back to the
  last proven row, and only ``OFFLINE_GRACE_DAYS`` of silence turns that into
  ``stale``.  A forged / unsigned list is ignored the same way - a fake ledger
  must never revoke a real customer.
* **A copied record does not travel.**  ``state/guard.bin`` is sealed (DPAPI on
  Windows, PC_ID-keyed elsewhere); on another PC it either refuses to open or
  names a different machine.
* **The gates.**  ``Api.guard_gate`` / ``Api.guard_startup_gate`` refuse a run
  and stop a running one when the licence goes bad, and a build without an
  embedded key runs unlocked (a developer build is never bricked).

Everything runs offline: the "network" is a fake fetcher over signed bytes, and
the activation window is replaced by a stub (no Tk in CI).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import timedelta

import pytest

import main_web
from admin_keymaker.store import AdminError, AdminStore
from client_guard import verifier as verifier_module
from client_guard.monitor import GuardMonitor
from client_guard.store import GuardStore
from client_guard.verifier import Guard
from msguard import gitapi, hwid, keyfmt, ledger, nettime, rsa, secretbox

PC_A = "a" * 64
PC_B = "b" * 64


@pytest.fixture(scope="module")
def keys():
    """One RSA-2048 pair for the whole module (keygen is the slow part)."""
    private, public = rsa.new_keypair(2048)
    return private, public, rsa.public_to_pem(public)


@pytest.fixture()
def state_dir():
    folder = tempfile.mkdtemp(prefix="msguard-test-")
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def make_row(private, key, *, pc=PC_A, days=30, status=ledger.STATUS_ACTIVE,
             customer="Priya Sharma", expiry=""):
    # The guard counts days against the **UTC** date (nettime), so mint the
    # fixture expiry from that same date.  Using local date.today() made these
    # tests flip by a day when the machine's timezone was ahead of UTC.
    utc_today = nettime.today_from(nettime.utc_now())
    row = ledger.LedgerRow(
        license_key=key,
        pc_id=pc,
        customer=customer,
        expiry=expiry or ledger.expiry_from_now(days, utc_today),
        status=status,
        issued_at=nettime.stamp(),
    )
    return row


def make_text(private, rows):
    return ledger.dumps(ledger.build_document(private, rows))


class Net:
    """A fake GitHub: ``.text`` is what the next fetch returns.

    ``date`` is the ``Date`` response header the real API always sends - the
    server's own clock, which is the only time a licence check may trust.
    """

    def __init__(self, text="", ok=True, date=""):
        self.text = text
        self.ok = ok
        self.date = date
        self.calls = 0

    def fetch(self, *args):
        self.calls += 1
        if not self.ok:
            return {"ok": False, "offline": True, "error": "no internet"}
        return {
            "ok": True, "text": self.text, "sha": f"sha{self.calls}",
            "source": "api", "date": self.date,
        }


def local_clock(allow_network=True):
    return {"now": nettime.utc_now(), "source": "local", "network": False}


def build_guard(state_dir, pem, *, pc=PC_A, net=None, clock=None, **kw):
    return Guard(
        state_dir,
        public_key_pem=pem,
        pc_id_fn=lambda _dir: pc,
        clock=clock or local_clock,
        fetcher=(net or Net()).fetch,
        **kw,
    )


# ---------------------------------------------------------------------------
# key format
# ---------------------------------------------------------------------------
def test_new_key_looks_right():
    key = keyfmt.new_key()
    assert key.startswith("MSH-")
    assert keyfmt.is_valid_key(key)
    assert keyfmt.normalize_key(key.lower()) == key
    assert keyfmt.normalize_key("  msh 2345 6789 abcd efgh ") == keyfmt.format_key("23456789ABCDEFGH")
    assert keyfmt.key_hint(key) == "..." + key[-4:]
    assert keyfmt.key_hash(key) == keyfmt.key_hash(key.lower())


@pytest.mark.parametrize("bad", ["", "MSH-", "MSH-1234", "OC-1234-5678-9012-3456", "hello"])
def test_bad_keys_are_refused(bad):
    assert not keyfmt.is_valid_key(bad)


# ---------------------------------------------------------------------------
# RSA + ledger
# ---------------------------------------------------------------------------
def test_rsa_signs_and_verifies(keys):
    private, public, pem = keys
    signature = rsa.sign_b64(private, b"hello ledger")
    assert rsa.verify_b64(public, b"hello ledger", signature)
    assert not rsa.verify_b64(public, b"hello ledgeR", signature)
    reloaded = rsa.load_public_key(pem)
    assert reloaded.key_id == public.key_id
    assert rsa.verify_b64(reloaded, b"hello ledger", signature)


def test_private_pem_round_trip(keys):
    private, public, _pem = keys
    text = rsa.private_to_pem(private)
    assert "PRIVATE KEY" in text
    again = rsa.load_private_key(text)
    assert again.public.key_id == public.key_id


def test_ledger_document_and_row_signatures(keys):
    private, public, _pem = keys
    key = keyfmt.new_key()
    text = make_text(private, [make_row(private, key)])
    document = ledger.loads(text)
    assert document["kind"] == ledger.LEDGER_KIND
    assert document["public_key_id"] == public.key_id
    assert ledger.verify_document(public, document) == (True, "signature valid")

    row = ledger.find_row(document, key)
    assert row is not None
    assert ledger.verify_row(public, row, key)[0]

    # the published file carries a hash, never the working key
    assert key not in text
    assert keyfmt.key_hash(key) in text


def test_editing_a_row_breaks_its_signature(keys):
    private, public, _pem = keys
    key = keyfmt.new_key()
    document = ledger.loads(make_text(private, [make_row(private, key)]))
    document["rows"][0]["expiry"] = "2099-01-01"          # the classic "extend it"
    assert not ledger.verify_row(public, document["rows"][0], key)[0]
    # ... and the document signature covers the rows too
    assert not ledger.verify_document(public, document)[0]


def test_deleting_a_row_breaks_the_document(keys):
    private, public, _pem = keys
    document = ledger.loads(
        make_text(private, [make_row(private, keyfmt.new_key()),
                            make_row(private, keyfmt.new_key())])
    )
    document["rows"].pop()
    assert not ledger.verify_document(public, document)[0]


def test_loads_refuses_junk():
    with pytest.raises(ledger.LedgerError):
        ledger.loads("not json")
    with pytest.raises(ledger.LedgerError):
        ledger.loads(json.dumps({"kind": "something/else", "rows": []}))
    with pytest.raises(ledger.LedgerError):
        ledger.loads(json.dumps({"kind": ledger.LEDGER_KIND}))


def test_days_left_and_lifetime():
    assert ledger.is_lifetime("lifetime")
    assert ledger.days_left("lifetime") is None
    assert ledger.days_left(ledger.expiry_from_now(10)) == 10
    assert ledger.days_left(ledger.expiry_from_now(-3)) == -3


# ---------------------------------------------------------------------------
# Guard: activation is all-or-nothing
# ---------------------------------------------------------------------------
def test_no_key_means_unlocked_not_locked_out(state_dir):
    """A build without an embedded key must never brick itself."""
    guard = build_guard(state_dir, "", net=Net())
    status = guard.status(check_online=False)
    assert status["unlocked"] is True
    assert status["code"] == verifier_module.CODE_NOT_CONFIGURED
    assert status["licensed"] is True


def test_an_untouched_pc_is_unlicensed(state_dir, keys):
    _private, _public, pem = keys
    guard = build_guard(state_dir, pem, net=Net())
    status = guard.status(check_online=False)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_UNLICENSED
    assert not os.path.exists(os.path.join(state_dir, "guard.bin"))


def test_activation_seals_a_record_and_reports_the_row(state_dir, keys):
    private, _public, pem = keys
    key = keyfmt.new_key()
    net = Net(make_text(private, [make_row(private, key)]))
    guard = build_guard(state_dir, pem, net=net)

    result = guard.activate(key.lower())              # typed carelessly
    assert result["licensed"] is True, result["reason"]
    assert result["code"] == verifier_module.CODE_OK
    assert result["key_hint"] == keyfmt.key_hint(key)
    assert result["customer"] == "Priya Sharma"
    assert result["days_left"] == 30
    assert os.path.exists(os.path.join(state_dir, "guard.bin"))

    record = GuardStore(state_dir, PC_A).load()
    assert record["key"] == key
    assert record["pc_id"] == PC_A
    assert record["row"]["key_hash"] == keyfmt.key_hash(key)

    # every later start is decided locally
    later = build_guard(state_dir, pem, net=Net(ok=False))
    status = later.status(check_online=False)
    assert status["licensed"] is True
    assert status["days_left"] == 30


def test_a_mistyped_key_leaves_no_record(state_dir, keys):
    private, _public, pem = keys
    net = Net(make_text(private, [make_row(private, keyfmt.new_key())]))
    guard = build_guard(state_dir, pem, net=net)

    result = guard.activate("MSH-1234-5678-9ABC-DEFG")      # 1 / 0 / I / L are illegal
    assert result["licensed"] is False
    assert result["code"] == verifier_module.CODE_BAD_KEY

    stranger = keyfmt.new_key()
    result = guard.activate(stranger)
    assert result["licensed"] is False
    assert result["code"] == verifier_module.CODE_NOT_LISTED
    assert not os.path.exists(os.path.join(state_dir, "guard.bin"))


def test_activation_needs_the_internet_once(state_dir, keys):
    private, _public, pem = keys
    key = keyfmt.new_key()
    net = Net(make_text(private, [make_row(private, key)]), ok=False)
    guard = build_guard(state_dir, pem, net=net)
    result = guard.activate(key)
    assert result["licensed"] is False
    assert result["code"] == verifier_module.CODE_OFFLINE
    assert "internet" in result["reason"].lower()
    assert not os.path.exists(os.path.join(state_dir, "guard.bin"))


def test_a_signed_row_may_not_be_reused_for_another_key(state_dir, keys):
    """A valid document signature does not rescue a row signed for other keys."""
    private, _public, pem = keys
    mine, other = keyfmt.new_key(), keyfmt.new_key()
    document = ledger.build_document(private, [make_row(private, mine)])
    document["rows"][0]["key_hash"] = keyfmt.key_hash(other)   # swap the hash
    payload = {key: value for key, value in document.items() if key != "signature"}
    document["signature"] = rsa.sign_b64(private, ledger.canonical_json(payload))
    net = Net(ledger.dumps(document))
    guard = build_guard(state_dir, pem, net=net)

    result = guard.activate(other)
    assert result["licensed"] is False
    assert result["code"] == verifier_module.CODE_TAMPERED
    assert not os.path.exists(os.path.join(state_dir, "guard.bin"))


def test_an_unbound_row_cannot_be_claimed(state_dir, keys):
    private, _public, pem = keys
    key = keyfmt.new_key()
    net = Net(make_text(private, [make_row(private, key, pc="")]))
    guard = build_guard(state_dir, pem, net=net)
    result = guard.activate(key)
    assert result["licensed"] is False
    assert result["code"] == verifier_module.CODE_WRONG_DEVICE
    assert "not bound" in result["reason"]
    assert not os.path.exists(os.path.join(state_dir, "guard.bin"))


# ---------------------------------------------------------------------------
# Guard: what the seller's list can do *after* activation
# ---------------------------------------------------------------------------
def activated(state_dir, private, pem, **row_kw):
    """A PC that already activated, plus its key and a fresh network."""
    key = keyfmt.new_key()
    first = Net(make_text(private, [make_row(private, key)]))
    assert build_guard(state_dir, pem, net=first).activate(key)["licensed"] is True
    net = Net(make_text(private, [make_row(private, key, **row_kw)]))
    return key, build_guard(state_dir, pem, net=net), net


def test_a_revocation_reaches_an_activated_pc(state_dir, keys):
    private, _public, pem = keys
    key, guard, net = activated(state_dir, private, pem)
    net.text = make_text(private, [make_row(private, key, status=ledger.STATUS_REVOKED)])

    status = guard.status(check_online=True)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_REVOKED
    assert "revoked" in status["reason"]

    # the revocation is remembered, so the next offline start refuses too
    again = build_guard(state_dir, pem, net=Net(ok=False))
    assert again.status(check_online=False)["code"] == verifier_module.CODE_REVOKED


def test_a_renewal_reaches_an_activated_pc(state_dir, keys):
    private, _public, pem = keys
    key, guard, net = activated(state_dir, private, pem)
    assert guard.status(check_online=False)["days_left"] == 30
    net.text = make_text(private, [make_row(private, key, days=400)])
    status = guard.status(check_online=True)
    assert status["licensed"] is True
    assert status["days_left"] == 400


def test_a_removed_row_refuses_but_keeps_the_proof(state_dir, keys):
    private, _public, pem = keys
    key, guard, net = activated(state_dir, private, pem)
    net.text = make_text(private, [make_row(private, keyfmt.new_key())])

    status = guard.status(check_online=True)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_NOT_LISTED

    # the last proven row is untouched, so an outage is still survivable
    offline = build_guard(state_dir, pem, net=Net(ok=False))
    assert offline.status(check_online=False)["licensed"] is True


def test_a_strict_build_deletes_the_record_a_final_refusal_names(state_dir, keys):
    """The shipped build must not keep a dead activation on disk.

    A record left behind is a *bypass*: the next start - or the same start with
    no internet - would read the cached row and quietly run a key the seller
    already revoked.
    """
    private, _public, pem = keys
    key = keyfmt.new_key()
    first = Net(make_text(private, [make_row(private, key)]))
    assert build_guard(state_dir, pem, net=first).activate(key)["licensed"] is True
    store = GuardStore(state_dir, "")
    assert store.exists is True

    net = Net(make_text(private, [make_row(private, key, status=ledger.STATUS_REVOKED)]))
    status = build_guard(state_dir, pem, net=net, purge_on_refusal=True).status(check_online=True)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_REVOKED
    assert status["purged"] is True
    assert store.exists is False                 # nothing cached can let it back in

    # ... and the next start cannot fall back to the row that was just deleted
    later = build_guard(state_dir, pem, net=Net(ok=False), purge_on_refusal=True)
    again = later.status(check_online=False)
    assert again["licensed"] is False
    assert again["unlocked"] is False
    assert again["code"] == verifier_module.CODE_UNLICENSED


def test_a_strict_build_keeps_the_record_when_the_list_is_no_proof(state_dir, keys):
    """An outage, a forged list or a broken file must never wipe a paid copy."""
    private, _public, pem = keys
    key = keyfmt.new_key()
    first = Net(make_text(private, [make_row(private, key)]))
    assert build_guard(state_dir, pem, net=first).activate(key)["licensed"] is True
    store = GuardStore(state_dir, "")

    rogue_private, _rogue_public = rsa.new_keypair(2048)
    forged = Net(
        make_text(rogue_private, [make_row(rogue_private, key, status=ledger.STATUS_REVOKED)])
    )
    status = build_guard(state_dir, pem, net=forged, purge_on_refusal=True).status(check_online=True)
    assert status["licensed"] is True
    assert status["online"] == "bad_signature"
    assert not status.get("purged")

    offline = build_guard(state_dir, pem, net=Net(ok=False), purge_on_refusal=True)
    assert offline.status(check_online=True)["licensed"] is True
    broken = build_guard(state_dir, pem, net=Net("{ not a ledger"), purge_on_refusal=True)
    assert broken.status(check_online=False)["licensed"] is True
    assert store.exists is True


def test_a_forged_list_cannot_revoke_anybody(state_dir, keys):
    """The classic crack: publish a list that says "revoked" with your own key."""
    private, _public, pem = keys
    key, _guard, _net = activated(state_dir, private, pem)
    rogue_private, _rogue_public = rsa.new_keypair(2048)
    forged = Net(
        make_text(
            rogue_private,
            [make_row(rogue_private, key, status=ledger.STATUS_REVOKED)],
        )
    )
    status = build_guard(state_dir, pem, net=forged).status(check_online=True)
    assert status["licensed"] is True
    assert status["online"] == "bad_signature"


def test_an_unreadable_list_is_not_a_refusal(state_dir, keys):
    private, _public, pem = keys
    _key, guard, net = activated(state_dir, private, pem)
    net.text = "{ this is not a ledger"
    status = guard.status(check_online=True)
    assert status["licensed"] is True
    assert status["online"] == "bad_document"


def test_an_unsigned_row_in_the_list_is_refused(state_dir, keys):
    private, _public, pem = keys
    key, guard, net = activated(state_dir, private, pem)
    document = ledger.build_document(private, [make_row(private, key)])
    document["rows"][0]["expiry"] = ledger.expiry_from_now(999)   # edit after signing
    payload = {name: value for name, value in document.items() if name != "signature"}
    document["signature"] = rsa.sign_b64(private, ledger.canonical_json(payload))
    net.text = ledger.dumps(document)

    status = guard.status(check_online=True)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_TAMPERED
    assert status["online"] == "bad_row"


def test_the_same_key_bound_to_another_pc_stops_working(state_dir, keys):
    """The seller moved the licence: this PC must notice on the next check."""
    private, _public, pem = keys
    key, guard, net = activated(state_dir, private, pem)
    net.text = make_text(private, [make_row(private, key, pc=PC_B)])
    status = guard.status(check_online=True)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_WRONG_DEVICE
    assert status["online"] == "other_pc"


def test_a_copied_record_does_not_activate_another_pc(state_dir, keys):
    """A ``state/guard.bin`` copied from PC A must not licence PC B."""
    private, _public, pem = keys
    _key, _guard, _net = activated(state_dir, private, pem)
    blob = open(os.path.join(state_dir, "guard.bin"), "rb").read()
    assert blob

    thief = build_guard(state_dir, pem, pc=PC_B, net=Net(ok=False))
    status = thief.status(check_online=False)
    assert status["licensed"] is False
    # DPAPI refuses to open it at all; the portable box names the other PC.
    assert status["code"] in (
        verifier_module.CODE_WRONG_DEVICE,
        verifier_module.CODE_UNLICENSED,
    )


def test_an_expired_row_refuses_and_a_lifetime_one_never_does(state_dir, keys):
    private, _public, pem = keys
    key = keyfmt.new_key()
    past = Net(make_text(private, [make_row(private, key, days=-1)]))
    guard = build_guard(state_dir, pem, net=past)
    assert guard.activate(key)["code"] == verifier_module.CODE_EXPIRED

    # a lifetime row activates and never counts down
    net = Net(make_text(private, [make_row(private, key, expiry="lifetime")]))
    guard = build_guard(state_dir, pem, net=net)
    result = guard.activate(key)
    assert result["licensed"] is True
    assert result["lifetime"] is True
    assert result["days_left"] is None
    status = guard.status(check_online=False)
    assert status["licensed"] is True and status["lifetime"] is True


def test_a_rolled_back_clock_is_refused(state_dir, keys):
    private, _public, pem = keys
    _key, _guard, _net = activated(state_dir, private, pem)
    GuardStore(state_dir, PC_A).update(last_seen="2099-01-01T00:00:00Z")
    status = build_guard(state_dir, pem, net=Net(ok=False)).status(check_online=False)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_ROLLBACK
    assert "date and time" in status["reason"]


def test_a_rewound_pc_clock_cannot_rewind_the_network_proof(state_dir, keys, monkeypatch):
    """The Windows clock must never overwrite a time the server proved.

    ``_remember`` used to stamp ``last_seen`` / ``last_check`` from the PC's own
    clock *after* an online check that had already received the server's
    ``Date``.  Setting the date back while online therefore rewound the proof,
    and the next offline start compared the rewound clock with the rewound
    stamps and saw nothing wrong at all.
    """
    private, _public, pem = keys
    _key, _guard, net = activated(state_dir, private, pem)

    proven = nettime.utc_now().replace(microsecond=0)  # what the server's Date says
    turned_back = proven - timedelta(days=400)    # what the customer sets
    monkeypatch.setattr(nettime, "utc_now", lambda: turned_back)

    net.date = nettime.stamp(proven)

    def clock(allow_network=True):
        # Online the app can reach the server's clock; offline it has only the
        # Windows date the customer just set back.
        if allow_network:
            return {"now": proven, "source": "network", "network": True}
        return {"now": turned_back, "source": "local", "network": False}

    status = build_guard(state_dir, pem, net=net, clock=clock).status(check_online=True)

    stored = GuardStore(state_dir, PC_A).load()
    seen = nettime.parse_stamp(stored["last_seen"])
    checked = nettime.parse_stamp(stored["last_check"])
    assert seen is not None and seen >= proven          # not turned_back
    assert checked is not None and checked >= proven
    # The online answer is licensed, so the local gate must agree - and the
    # local gate sees a clock behind the proof.
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_ROLLBACK


def test_a_forgotten_licence_goes_stale_after_the_grace(state_dir, keys):
    private, _public, pem = keys
    _key, _guard, _net = activated(state_dir, private, pem)
    GuardStore(state_dir, PC_A).update(last_check="2020-01-01T00:00:00Z")

    status = build_guard(state_dir, pem, net=Net(ok=False)).status(check_online=False)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_STALE
    assert "7 days" in status["reason"]

    # a build with no grace never goes stale
    lenient = build_guard(state_dir, pem, net=Net(ok=False), offline_grace_days=0)
    assert lenient.status(check_online=False)["licensed"] is True


def test_a_tampered_record_is_refused(state_dir, keys):
    private, _public, pem = keys
    _key, _guard, _net = activated(state_dir, private, pem)
    store = GuardStore(state_dir, PC_A)
    row = dict(store.row() or {})
    row["expiry"] = ledger.expiry_from_now(9999)          # "extend it myself"
    store.update(row=row)
    status = build_guard(state_dir, pem, net=Net(ok=False)).status(check_online=False)
    assert status["licensed"] is False
    assert status["code"] == verifier_module.CODE_TAMPERED


def test_deactivate_forgets_the_record(state_dir, keys):
    private, _public, pem = keys
    _key, _guard, _net = activated(state_dir, private, pem)
    guard = build_guard(state_dir, pem, net=Net(ok=False))
    guard.deactivate()
    assert not os.path.exists(os.path.join(state_dir, "guard.bin"))
    assert guard.status(check_online=False)["code"] == verifier_module.CODE_UNLICENSED


def test_deactivate_writes_a_marker_that_blocks_auto_restore(state_dir, keys):
    private, _public, pem = keys
    flag = os.path.join(state_dir, verifier_module.DEACTIVATED_FLAG)
    key = keyfmt.new_key()
    # A PC that deactivates, with the seller's list still holding an *active*
    # row for it — the exact case where auto_restore would otherwise log the
    # customer straight back in.
    net = Net(make_text(private, [make_row(private, key)]))
    guard = build_guard(state_dir, pem, net=net)
    guard.deactivate()
    assert os.path.exists(flag)

    # The marker records *which* PC logged itself out (support evidence).
    recorded = open(flag, encoding="utf-8").read()
    assert PC_A in recorded

    # auto_restore is skipped: no seal is written, the app stops at the key box.
    result = guard.auto_restore()
    assert result["licensed"] is False
    assert result.get("deactivated") is True
    assert not os.path.exists(os.path.join(state_dir, "guard.bin"))

    # The startup verdict agrees (no online check needed to stay logged out).
    assert guard.status(check_online=False)["licensed"] is False


def test_entering_a_key_clears_the_deactivation_marker(state_dir, keys):
    private, _public, pem = keys
    flag = os.path.join(state_dir, verifier_module.DEACTIVATED_FLAG)
    key = keyfmt.new_key()
    net = Net(make_text(private, [make_row(private, key)]))
    guard = build_guard(state_dir, pem, net=net)
    guard.deactivate()
    assert os.path.exists(flag)

    assert guard.activate(key)["licensed"] is True
    assert not os.path.exists(flag)


def test_restore_my_licence_clears_the_marker_and_restores(state_dir, keys):
    private, _public, pem = keys
    flag = os.path.join(state_dir, verifier_module.DEACTIVATED_FLAG)
    key = keyfmt.new_key()
    net = Net(make_text(private, [make_row(private, key)]))
    guard = build_guard(state_dir, pem, net=net)
    guard.deactivate()
    assert os.path.exists(flag)

    result = guard.restore_from_ledger()
    assert result["licensed"] is True
    assert result.get("restored") is True
    assert not os.path.exists(flag)
    assert os.path.exists(os.path.join(state_dir, "guard.bin"))


def test_summary_reads_like_a_sentence(state_dir, keys):
    private, _public, pem = keys
    key, guard, _net = activated(state_dir, private, pem)
    line = guard.summary(guard.status(check_online=False))
    assert line.startswith("active · 30 days left · key ")
    assert keyfmt.key_hint(key) in line
    assert guard.summary({"unlocked": True, "code": "not_configured"}) == (
        "unlocked (not_configured)"
    )
    assert guard.summary({"code": "revoked", "reason": "gone"}).startswith("revoked:")


# ---------------------------------------------------------------------------
# The sealed box, the hardware id and the GitHub transport
# ---------------------------------------------------------------------------
def test_the_sealed_box_refuses_another_machines_key():
    blob = secretbox.protect(
        b'{"key": "MSH-..."}', entropy=b"msguard/test", machine_secret=b"pc-a",
        prefer_dpapi=False,
    )
    assert secretbox.unprotect(
        blob, entropy=b"msguard/test", machine_secret=b"pc-a"
    ) == b'{"key": "MSH-..."}'
    with pytest.raises(secretbox.BoxError):
        secretbox.unprotect(blob, entropy=b"msguard/test", machine_secret=b"pc-b")
    with pytest.raises(secretbox.BoxError):
        secretbox.unprotect(blob, entropy=b"other", machine_secret=b"pc-a")


def test_the_hardware_id_is_stable_and_readable():
    # Only hardware serials count.  MachineGuid, the volume serial, the MAC
    # and the computer name all change on a format (or on a docking station),
    # so they must never reach the hash.
    facts = {"cpu": "BFEBFBFF000906EA", "board": "MB-1234", "disk": "WD-ABC"}
    first = hwid.pc_id_from_facts(facts)
    assert first == hwid.pc_id_from_facts(dict(facts))
    assert len(first) == 64 and hwid.is_pc_id(first)
    shown = hwid.format_pc_id(first)
    # The display id is the short, typable form: OC-XXXX-XXXX-XXXX (12 hex).
    assert shown.startswith("OC-"), shown
    assert len(shown) == 17, shown
    assert shown == "OC-" + "-".join(
        first.upper()[index:index + 4] for index in range(0, 12, 4)
    ), shown
    assert hwid.is_pc_id(shown)
    # A short id is satisfied by the full hash it prefixes, never the reverse.
    assert hwid.expand_pc_id(shown, first)
    assert not hwid.expand_pc_id("OC-FFFF-FFFF-FFFF", first)
    # Builds before the 12-hex form printed 16 hex characters; a key minted
    # then must keep activating after an update.
    legacy = "OC-" + "-".join(first.upper()[index:index + 4] for index in range(0, 16, 4))
    assert len(legacy) == 22
    assert hwid.is_pc_id(legacy)
    assert hwid.expand_pc_id(legacy, first)
    assert hwid.normalize_pc_id(legacy) == legacy.replace("-", "")[2:]
    # A different machine's hash must never match, whatever the form.
    other = hwid.pc_id_from_facts({**facts, "cpu": "0000000000000000"})
    assert not hwid.expand_pc_id(shown, other)
    assert not hwid.expand_pc_id(legacy, other)
    assert hwid.normalize_pc_id(first) == first
    assert hwid.pc_id_short(first).startswith("...")
    assert hwid.pc_id_from_facts({}) == ""
    # A reinstall changes every software fact - the id must not move.
    assert hwid.pc_id_from_facts(
        {**facts, "guid": "NEW-GUID", "volume": "999", "mac": "ff:ff", "machine": "NEWPC"}
    ) == first
    # No hardware facts at all means "no id", never an invented one.
    assert hwid.pc_id_from_facts({"guid": "x", "volume": "y", "mac": "z"}) == ""


def test_an_unpublished_gist_is_not_a_broken_list(keys, state_dir):
    """A Gist the seller never published to carries its seed document.

    ``{"updated_at": …, "licenses": []}`` has no ``rows`` at all, so the honest
    answer is "your key is not on the server", not a parser message about a
    broken licence list.
    """
    _private, _public, pem = keys
    net = Net('{"updated_at": "2026-11-11T00:00:00Z", "licenses": []}')
    guard = build_guard(state_dir, pem, net=net)
    result = guard.activate(keyfmt.new_key())
    assert result["code"] == verifier_module.CODE_NOT_LISTED
    assert "not published" in result["reason"]
    assert result["licensed"] is False
    # Garbage is still reported as a broken list, never as "not published".
    net.text = "<html>nope</html>"
    broken = build_guard(state_dir, pem, net=net).activate(keyfmt.new_key())
    assert broken["code"] == verifier_module.CODE_BAD_LEDGER


def test_sign_cli_reads_a_real_ledger_and_refuses_a_broken_one(keys, tmp_path):
    """The seller's signer must survive the Gist's seed document.

    The licence Gist starts life as ``{"updated_at": …, "licenses": []}`` - not
    a ledger at all.  ``sync_from_git`` caches exactly those bytes beside the
    exe, so refusing them would block the very first publish; a **real** ledger
    that no longer verifies is still refused, because overwriting it would drop
    every other customer's key.
    """
    private, _public, _pem = keys
    from admin_keymaker import sign_cli

    path = tmp_path / "licenses.json"
    path.write_text(
        '{"updated_at": "2026-11-11T00:00:00Z", "licenses": []}', encoding="utf-8"
    )
    assert sign_cli._load_existing(str(path), private) == []

    row = make_row(private, keyfmt.new_key())
    document = ledger.build_document(private, [row])
    path.write_text(ledger.dumps(document), encoding="utf-8")
    rows = sign_cli._load_existing(str(path), private)
    assert len(rows) == 1 and rows[0]["key_hash"] == row.key_hash

    # Editing a signed ledger breaks the document signature: refused, not lost.
    tampered = dict(document)
    tampered["generated_at"] = "2030-01-01T00:00:00Z"
    path.write_text(ledger.dumps(tampered), encoding="utf-8")
    with pytest.raises(SystemExit):
        sign_cli._load_existing(str(path), private)
    assert ledger.loads(path.read_text(encoding="utf-8"))["generated_at"] == \
        "2030-01-01T00:00:00Z"


def test_git_urls_and_repository_names():
    assert gitapi.parse_repo("Annku-z00/MeeshoGuard") == ("Annku-z00", "MeeshoGuard")
    assert gitapi.parse_repo("https://github.com/Annku-z00/MeeshoGuard.git") == (
        "Annku-z00",
        "MeeshoGuard",
    )
    with pytest.raises(gitapi.GitError):
        gitapi.parse_repo("not a repo")
    url = gitapi.contents_url("a/b", "licenses.json", "main")
    assert url == "https://api.github.com/repos/a/b/contents/licenses.json?ref=main"


def test_the_public_read_prefers_the_api_and_falls_back_to_raw():
    seen = []

    def api_only(method, url, headers, body, timeout):
        seen.append((method, url))
        if "/contents/" in url:
            return 500, b'{"message": "boom"}'
        return 200, b'{"kind": "msguard/license-ledger", "rows": []}'

    answer = gitapi.read_public_text("a/b", "licenses.json", "main", request=api_only)
    assert answer["ok"] is True
    assert answer["source"] == "raw"
    assert "boom" in answer["warning"]
    assert any("/contents/" in url for _method, url in seen)


def test_a_missing_ledger_is_an_answer_not_an_outage():
    def not_found(method, url, headers, body, timeout):
        return 404, b'{"message": "Not Found"}'

    answer = gitapi.read_public_text("a/b", request=not_found)
    assert answer["ok"] is False
    assert answer.get("missing") is True
    assert "not published" in answer["error"]


def test_publishing_without_a_token_is_refused_before_the_network():
    def explode(*_args, **_kw):
        raise AssertionError("the network must not be touched")

    answer = gitapi.publish_ledger("a/b", "{}", token="", request=explode)
    assert answer["ok"] is False
    assert "token" in answer["error"]


# ---------------------------------------------------------------------------
# The 30-minute monitor
# ---------------------------------------------------------------------------
def test_the_monitor_reports_only_changes(state_dir, keys):
    private, _public, pem = keys
    key, guard, net = activated(state_dir, private, pem)
    seen = []
    monitor = GuardMonitor(guard, on_change=seen.append)

    monitor.check_now()                       # the first tick stays silent
    assert monitor.checks == 1
    assert seen == []
    assert monitor.interval == 30 * 60

    net.text = make_text(private, [make_row(private, key, status=ledger.STATUS_REVOKED)])
    verdict = monitor.check_now()
    assert verdict["code"] == verifier_module.CODE_REVOKED
    assert [item["code"] for item in seen] == [verifier_module.CODE_REVOKED]

    monitor.check_now()                       # same answer: no second toast
    assert len(seen) == 1


def test_a_crashing_callback_never_breaks_the_monitor(state_dir, keys):
    private, _public, pem = keys
    key, guard, net = activated(state_dir, private, pem)
    monitor = GuardMonitor(guard, on_change=lambda _v: 1 / 0)
    monitor.check_now()
    net.text = make_text(private, [make_row(private, key, status=ledger.STATUS_REVOKED)])
    assert monitor.check_now()["code"] == verifier_module.CODE_REVOKED


def test_the_monitor_thread_starts_once_and_stops(state_dir, keys):
    private, _public, pem = keys
    _key, guard, _net = activated(state_dir, private, pem)
    monitor = GuardMonitor(guard, interval=3600.0)
    assert monitor.start() is True
    assert monitor.start() is False            # idempotent
    assert monitor.running is True
    monitor.stop()
    assert monitor.running is False


# ---------------------------------------------------------------------------
# The bridge: the two gates in main_web.Api
# ---------------------------------------------------------------------------
class FakeGuard:
    """A stand-in for :class:`client_guard.verifier.Guard`."""

    def __init__(self, verdict=None, *, boom=False):
        self.verdict = dict(verdict or {})
        self.boom = boom
        self.checks = []
        self.activated = []
        self.refreshed = 0
        self.deactivated = 0
        self.pc_id_display = "PC-aaaaaaaa-bbbbbbbb"

    def status(self, check_online=True):
        self.checks.append(bool(check_online))
        if self.boom:
            raise RuntimeError("licence read exploded")
        return dict(self.verdict)

    def summary(self, status=None):
        return "stub summary"

    def activate(self, key):
        self.activated.append(key)
        return dict(self.verdict)

    def refresh_online(self):
        self.refreshed += 1
        return dict(self.verdict)

    def deactivate(self):
        self.deactivated += 1

    def deactivate(self):
        self.deactivated += 1


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """A real :class:`main_web.Api` rooted in a temporary folder."""
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    return main_web.Api()


def test_a_dev_build_without_a_key_runs_unlocked(api, monkeypatch):
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: False)
    assert api._guard_configured() is False
    assert api.guard_startup_gate() is True     # no gate, no network, no window


def test_the_run_gate_is_local_and_reads_the_sealed_verdict(api, monkeypatch):
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    guard = FakeGuard({"licensed": True, "code": "ok"})
    monkeypatch.setattr(api, "_guard", guard)
    assert api.guard_gate() == ""
    assert guard.checks == [False]              # never waits on GitHub
    assert api._licence_gate() == ""

    guard.verdict = {"licensed": False, "code": "revoked", "reason": "revoked by seller"}
    assert api.guard_gate() == "licence problem - revoked by seller"


def test_the_startup_gate_opens_the_activation_window(api, monkeypatch):
    """A refused start hands the customer the activation screen, not a hang."""
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    guard = FakeGuard({"licensed": False, "code": "unlicensed", "reason": "not activated"})
    monkeypatch.setattr(api, "_guard", guard)

    asked = {}

    def fake_window(the_guard, **kwargs):
        asked["guard"] = the_guard
        return {"licensed": True, "code": "ok"}

    import client_guard.ui as guard_ui

    monkeypatch.setattr(guard_ui, "prompt_activation", fake_window)
    assert api.guard_startup_gate() is True
    assert guard.checks == [True]                # one online check, then the window
    assert asked["guard"] is guard


def test_the_startup_gate_closes_the_app_when_activation_is_cancelled(api, monkeypatch):
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    monkeypatch.setattr(
        api, "_guard",
        FakeGuard({"licensed": False, "code": "unlicensed", "reason": "not activated"}),
    )
    import client_guard.ui as guard_ui

    monkeypatch.setattr(
        guard_ui, "prompt_activation",
        lambda _guard, **kwargs: {"licensed": False, "code": "unlicensed", "reason": "cancelled"},
    )
    assert api.guard_startup_gate() is False


def test_the_startup_gate_fails_closed_on_an_internal_error(api, monkeypatch):
    """A broken / tampered licence core must never unlock the app."""
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    monkeypatch.setattr(api, "_guard", FakeGuard(boom=True))
    assert api.guard_startup_gate() is False
    assert api.guard_startup_check() is False
    assert "configuration_corrupted" in api.guard_gate()


def test_a_dev_workspace_still_runs_unlocked_without_the_licence_core(api, monkeypatch):
    """An authorised local dev workspace is the one allowed bypass."""
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: False)
    monkeypatch.delenv("ORDERCART_RELEASE", raising=False)
    assert api._guard_configuration_problem() == ""
    assert api.guard_startup_check() is True


def test_a_shipped_build_with_no_public_key_is_configuration_corrupted(api, monkeypatch):
    """A frozen build without its licence core fails closed."""
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: False)
    monkeypatch.setenv("ORDERCART_RELEASE", "1")
    try:
        assert api._guard_configured() is True
        assert api._guard_configuration_problem() != ""
        assert api.guard_startup_check() is False
        assert api.guard_startup_gate() is False
        # The UI and the RUN gate must agree with the start-up check: the
        # legacy verifier treats an empty key as trusted, so falling through
        # to it here used to open the window unlocked.
        state = api.get_licence_state(check_online=False)
        assert state["trusted"] is False
        assert state["configured"] is False
        assert state["code"] == "configuration_corrupted"
        guard_state = api.get_guard_state(check_online=False)
        assert guard_state["licensed"] is False
        assert guard_state["unlocked"] is False
        assert "configuration_corrupted" in api.guard_gate()
        assert api._licence_gate() != ""
    finally:
        monkeypatch.delenv("ORDERCART_RELEASE", raising=False)


def test_a_shipped_build_with_an_unreadable_public_key_fails_closed(api, monkeypatch):
    """A key that is present but cannot be parsed must not unlock the app."""
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    monkeypatch.setattr(main_web.guard_pubkey, "public_key", lambda: None)
    monkeypatch.setenv("ORDERCART_RELEASE", "1")
    try:
        assert api._guard_configured() is True
        assert api._guard_configuration_problem() != ""
        assert api.guard_startup_check() is False
        state = api.get_guard_state(check_online=False)
        assert state["licensed"] is False
        assert state["unlocked"] is False
        assert state["configured"] is False
        assert state["code"] == "configuration_corrupted"
        assert "configuration_corrupted" in api.guard_gate()
        assert api.activate_guard("MSH-1234-5678-9012-3456")["ok"] is False
        assert api.restore_guard()["ok"] is False
    finally:
        monkeypatch.delenv("ORDERCART_RELEASE", raising=False)


def test_the_monitor_is_started_once_and_only_when_configured(api, monkeypatch):
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: False)
    api.start_guard_monitor()
    assert api._guard_monitor is None

    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    monkeypatch.setattr(api, "_guard", FakeGuard({"licensed": True, "code": "ok"}))
    api.start_guard_monitor()
    monitor = api._guard_monitor
    assert monitor is not None
    assert monitor.interval == 30 * 60            # half an hour, not the test floor
    api.start_guard_monitor()
    assert api._guard_monitor is monitor          # never two threads
    monitor.stop()
    api._guard_monitor = None


def test_a_licence_that_dies_mid_run_stops_the_run(api):
    api._running.set()
    api._log_lines = []
    api._emit_log = lambda message: api._log_lines.append(message)
    api._on_guard_change({"licensed": False, "code": "revoked", "reason": "revoked by seller"})
    assert api._control.stopped is True
    assert any("LICENCE:" in line for line in api._log_lines)
    assert any(line.startswith("ERROR:") and "stopped" in line for line in api._log_lines)


def test_a_healthy_licence_never_stops_the_run(api):
    api._running.set()
    api._log_lines = []
    api._emit_log = lambda message: api._log_lines.append(message)
    api._on_guard_change({"licensed": True, "code": "ok", "days_left": 12})
    assert api._control.stopped is False
    assert any("LICENCE:" in line for line in api._log_lines)


def test_the_guard_config_reads_the_licence_block(api):
    api.config["licence"] = {
        "msguard_repo": "owner/repo",
        "msguard_path": "lic.json",
        "msguard_branch": "dev",
        "offline_grace_days": 3,
    }
    cfg = api._guard_config()
    assert cfg == {
        "repo": "owner/repo",
        "path": "lic.json",
        "branch": "dev",
        "gist_id": main_web.guard_pubkey.GIST_ID,
        "gist_file": main_web.guard_pubkey.GIST_FILE,
        "offline_grace_days": 3,
        "require_online": False,
    }

    api.config["licence"] = {}
    defaults = api._guard_config()
    assert defaults["repo"] == main_web.guard_pubkey.LEDGER_REPO
    assert defaults["path"] == main_web.guard_pubkey.LEDGER_PATH
    assert defaults["branch"] == main_web.guard_pubkey.LEDGER_BRANCH
    assert defaults["gist_id"] == main_web.guard_pubkey.GIST_ID
    assert defaults["offline_grace_days"] == 7


def test_a_shipped_build_pins_the_licence_endpoint(api, monkeypatch):
    """data/config.yaml is customer-writable; it cannot redirect the ledger."""
    api.config["licence"] = {
        "msguard_gist": "0123456789abcdef0123456789abcdef",
        "msguard_gist_file": "mine.txt",
        "msguard_repo": "attacker/repo",
        "offline_grace_days": 3650,
    }
    monkeypatch.setattr(main_web, "_is_development_build", lambda: False)

    cfg = api._guard_config()

    assert cfg["gist_id"] == main_web.guard_pubkey.GIST_ID
    assert cfg["gist_file"] == main_web.guard_pubkey.GIST_FILE
    assert cfg["repo"] == main_web.guard_pubkey.LEDGER_REPO
    assert cfg["path"] == main_web.guard_pubkey.LEDGER_PATH
    assert cfg["offline_grace_days"] == 7


def test_the_bridge_reports_the_verdict_and_the_pc_id(api, monkeypatch):
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    guard = FakeGuard({"licensed": False, "code": "unlicensed", "reason": "not activated"})
    monkeypatch.setattr(api, "_guard", guard)

    state = api.get_guard_state(check_online=False)
    assert state["code"] == "unlicensed"
    assert state["configured"] is True
    assert state["summary"] == "stub summary"
    assert state["pc_id_display"] == guard.pc_id_display
    assert guard.checks == [False]

    copied = api.copy_pc_id()
    assert copied["ok"] is True
    assert copied["pc_id"] == guard.pc_id_display

    activated = api.activate_guard("MSH-2345-6789-ABCD-EFGH")
    assert guard.activated == ["MSH-2345-6789-ABCD-EFGH"]
    assert activated["summary"] == "stub summary"

    assert api.check_guard()["code"] == "unlicensed"
    assert guard.refreshed == 1
    assert api.deactivate_guard()["ok"] is True
    assert guard.deactivated == 1


def test_a_startup_check_catches_a_key_revoked_while_the_app_was_closed(api, monkeypatch):
    """The window must never open on a key the seller revoked overnight."""
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    guard = FakeGuard({"licensed": False, "code": "revoked", "reason": "revoked by seller"})
    monkeypatch.setattr(api, "_guard", guard)

    assert api.guard_startup_check() is False
    assert guard.checks == [True]                 # one live fetch, no cached answer

    state = api.get_licence_state()               # the page reads the same verdict
    assert state["trusted"] is False
    assert state["activated"] is False
    assert state["lock_reason"] == main_web._LOCK_REASON
    assert guard.checks == [True, True]


def test_check_again_asks_the_seller_list_not_the_cache(api, monkeypatch):
    """A mid-session Revoke / Delete lands on the next *Check again*."""
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    guard = FakeGuard({"licensed": True, "code": "ok", "days_left": 20})
    monkeypatch.setattr(api, "_guard", guard)
    assert api.get_licence_state()["trusted"] is True

    # the seller presses Revoke in the key maker while this window is open
    guard.verdict = {"licensed": False, "code": "not_listed", "reason": "no longer published"}
    state = api.check_licence()                   # the old bridge name, strict path
    assert guard.refreshed == 1                   # one live fetch ...
    assert state["trusted"] is False
    assert state["lock_reason"] == main_web._LOCK_REASON
    assert api.check_guard()["code"] == "not_listed"
    assert guard.refreshed == 2

    # ... and the keyless aliases the older page speaks route to the strict guard
    assert api.deactivate_licence()["ok"] is True
    assert guard.deactivated == 1

    # Only a *final* refusal gets the lock line: an outage, a forged list or an
    # unsigned record must never tell the customer their licence was revoked.
    for code in ("offline", "bad_document", "bad_signature", "stale", "unlicensed", "tampered"):
        assert "lock_reason" not in api._guard_state({"licensed": False, "code": code})
    for code in sorted(main_web._LOCK_CODES):
        state = api._guard_state({"licensed": False, "code": code})
        assert state["lock_reason"] == main_web._LOCK_REASON


# ---------------------------------------------------------------------------
# The seller's key generator
# ---------------------------------------------------------------------------
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_generator():
    """Import ``tools/generate_msguard_keys.py`` without a ``tools`` package."""
    import importlib.util

    path = os.path.join(REPO, "tools", "generate_msguard_keys.py")
    spec = importlib.util.spec_from_file_location("generate_msguard_keys", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_key_generator_wires_every_file(tmp_path):
    """One run writes both private copies and embeds the public half."""
    generator = load_generator()
    shutil.copytree(os.path.join(REPO, "client_guard"),
                    os.path.join(tmp_path, "client_guard"))

    summary = generator.generate(bits=1024, root=str(tmp_path))
    private_text = open(summary["private"], encoding="utf-8").read()
    assert "PRIVATE KEY" in private_text
    public_text = open(summary["public"], encoding="utf-8").read()
    assert "PUBLIC KEY" in public_text
    assert os.path.exists(summary["keymaker"])

    # the customer app's constant can be parsed back into the same key
    embedded = open(summary["module"], encoding="utf-8").read()
    start = embedded.index('PUBLIC_KEY_PEM = """') + len('PUBLIC_KEY_PEM = """')
    pem = embedded[start:embedded.index('"""', start)]
    assert rsa.load_public_key(pem).key_id == summary["key_id"]

    # a second run refuses to overwrite the signing key
    with pytest.raises(SystemExit):
        generator.generate(bits=1024, root=str(tmp_path))
    assert generator.generate(bits=1024, root=str(tmp_path), force=True)["key_id"]


# ---------------------------------------------------------------------------
# End to end: KeyMaker mints, GitHub publishes, OrderCart obeys
# ---------------------------------------------------------------------------
def test_the_whole_loop_seller_to_customer(tmp_path, keys):
    """Mint -> publish -> activate -> revoke -> restore, all offline."""
    private, _public, pem = keys
    seller = AdminStore(str(tmp_path / "keymaker"))
    os.makedirs(seller.folder, exist_ok=True)
    with open(seller.private_path, "w", encoding="ascii") as handle:
        handle.write(rsa.private_to_pem(private))

    # Same UTC date the customer guard counts against (see make_row).
    row = seller.add(
        "Priya Sharma",
        PC_A,
        expiry=ledger.expiry_from_now(30, nettime.today_from(nettime.utc_now())),
    )
    key = row["key"]
    net = Net(seller.ledger_text())
    guard = build_guard(str(tmp_path / "state"), pem, net=net)

    assert key not in net.text                 # the list never carries the key
    assert keyfmt.key_hash(key) in net.text
    status = guard.activate(key)
    assert status["licensed"] is True, status["reason"]
    assert status["customer"] == "Priya Sharma"
    assert guard.status(check_online=False)["days_left"] == 30

    # the seller revokes it: the running app finds out on its next check
    seller.revoke(key)
    net.text = seller.ledger_text()
    assert guard.status(check_online=True)["code"] == verifier_module.CODE_REVOKED

    # ... and restoring + extending brings it back
    seller.restore(key)
    seller.extend(key, 400)
    net.text = seller.ledger_text()
    back = guard.status(check_online=True)
    assert back["licensed"] is True
    assert back["days_left"] >= 399


def test_keymaker_refuses_a_bad_pc_id_and_rebinds(tmp_path, keys):
    """One key, one PC: the seller only has to move the row to move the licence."""
    private, _public, pem = keys
    seller = AdminStore(str(tmp_path / "keymaker"))
    os.makedirs(seller.folder, exist_ok=True)
    with open(seller.private_path, "w", encoding="ascii") as handle:
        handle.write(rsa.private_to_pem(private))

    with pytest.raises(AdminError):
        seller.add("Priya Sharma", "PC-1")            # not a 64-hex id
    with pytest.raises(AdminError):
        seller.add("")                                # the name is required

    row = seller.add("Priya Sharma", PC_A, days=30)
    key = row["key"]
    with pytest.raises(AdminError):
        seller.add("Second", PC_A, license_key=key)    # duplicate key
    assert seller.by_key(key)["customer"] == "Priya Sharma"
    assert seller.find("priya")[0]["key"] == key

    state = str(tmp_path / "state")
    net = Net(seller.ledger_text())
    assert build_guard(state, pem, net=net).activate(key)["licensed"] is True

    # the seller moves the licence to the customer's new PC
    seller.rebind(key, PC_B)
    net.text = seller.ledger_text()
    moved = build_guard(state, pem, net=net).status(check_online=True)
    assert moved["code"] == verifier_module.CODE_WRONG_DEVICE

    # ... and an activated PC that is rebound must re-activate
    assert seller.unbind(key)["pc_id"] == ""
    net.text = seller.ledger_text()
    assert build_guard(state, pem, net=net).status(
        check_online=True
    )["code"] == verifier_module.CODE_WRONG_DEVICE


# ---------------------------------------------------------------------------
# A key is only live once it is PUBLISHED - and a formatted PC finds it again
# ---------------------------------------------------------------------------
def test_a_key_never_published_does_not_activate(keys, state_dir):
    """Generated in KeyMaker but not pushed: the ledger has no row for it."""
    private, _public, pem = keys
    net = Net(make_text(private, []))          # published, but without this key
    guard = build_guard(state_dir, pem, net=net)
    verdict = guard.activate(keyfmt.new_key())
    assert verdict["licensed"] is False
    assert verdict["code"] == verifier_module.CODE_NOT_LISTED
    assert "not published" in verdict["reason"].lower()


def test_a_row_that_is_not_active_does_not_activate(keys, state_dir):
    """A row with any status other than "active" is refused."""
    private, _public, pem = keys
    key = keyfmt.new_key()
    for status in ("pending", "draft", ""):
        row = make_row(private, key, status=status)
        guard = build_guard(state_dir, pem, net=Net(make_text(private, [row])))
        verdict = guard.activate(key)
        assert verdict["licensed"] is False, status
        assert verdict["code"] == verifier_module.CODE_NOT_ACTIVE, status
        assert verdict["reason"] == "Key not published or not active on server"


def test_a_formatted_pc_restores_its_licence_without_the_key(keys, state_dir):
    """The hardware id survives a format, so the row is found again."""
    private, _public, pem = keys
    key = keyfmt.new_key()
    row = make_row(private, key, pc=PC_A)
    net = Net(make_text(private, [row]))

    # A freshly formatted PC: no sealed record at all.
    fresh = build_guard(state_dir, pem, net=net)
    assert fresh.store.load() in (None, {})
    verdict = fresh.status()
    assert verdict["licensed"] is True
    assert verdict.get("restored") is True
    # The seal was written, so the next start needs no network round trip.
    assert fresh.store.load()

    # Second launch: the restored seal keeps the app licensed.
    again = build_guard(state_dir, pem, net=net)
    assert again.status()["licensed"] is True


def test_restore_matches_a_row_bound_to_the_short_display_id(keys, state_dir):
    """The seller signs the short ``OC-XXXX-XXXX-XXXX`` id (all the customer's
    activation card shows), so auto-restore must match it as a **prefix** of the
    machine's full 64-hex hash — the same rule activation uses everywhere else.
    A strict equality would refuse every real key and lock the customer out
    after a reformat (the classic "no licence is registered for this PC")."""
    private, _public, pem = keys
    key = keyfmt.new_key()
    short = hwid.format_pc_id(PC_A)              # OC-aaaa-aaaa-aaaa (12 hex)
    assert short.startswith("OC-")
    assert hwid.expand_pc_id(short, PC_A)        # the prefix rule must hold
    row = make_row(private, key, pc=short)       # bound the way KeyMaker binds
    net = Net(make_text(private, [row]))

    # A freshly formatted PC: no sealed record, so auto-restore runs.
    fresh = build_guard(state_dir, pem, net=net)  # pc defaults to PC_A (full hash)
    assert fresh.store.load() in (None, {})
    verdict = fresh.status()
    assert verdict["licensed"] is True
    assert verdict.get("restored") is True
    assert fresh.store.load()


def test_restore_refuses_a_revoked_or_foreign_row(keys, state_dir):
    private, _public, pem = keys
    key = keyfmt.new_key()

    revoked = make_row(private, key, pc=PC_A, status=ledger.STATUS_REVOKED)
    guard = build_guard(state_dir, pem, net=Net(make_text(private, [revoked])))
    verdict = guard.auto_restore()
    assert verdict["licensed"] is False
    assert verdict["code"] == verifier_module.CODE_REVOKED

    foreign = make_row(private, key, pc=PC_B)
    guard2 = build_guard(state_dir + "-2", pem, net=Net(make_text(private, [foreign])))
    verdict2 = guard2.auto_restore()
    assert verdict2["licensed"] is False
    assert verdict2["code"] == verifier_module.CODE_NOT_LISTED

    expired = make_row(private, key, pc=PC_A, expiry="2000-01-01")
    guard3 = build_guard(state_dir + "-3", pem, net=Net(make_text(private, [expired])))
    verdict3 = guard3.auto_restore()
    assert verdict3["licensed"] is False
    assert verdict3["code"] == verifier_module.CODE_EXPIRED


def test_require_online_refuses_a_cached_offline_verdict(api, monkeypatch):
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    api.config.setdefault("licence", {})["require_online"] = True
    guard = FakeGuard({"licensed": True, "code": "ok", "online": "offline"})
    monkeypatch.setattr(api, "_guard", guard)
    assert api.guard_startup_check() is False
    state = api.get_guard_state(check_online=True)
    assert state["licensed"] is False
    assert state["trusted"] is False
    assert state["code"] == "offline"


def test_require_online_still_allows_a_live_verdict(api, monkeypatch):
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    api.config.setdefault("licence", {})["require_online"] = True
    guard = FakeGuard({"licensed": True, "code": "ok", "online": "live"})
    monkeypatch.setattr(api, "_guard", guard)
    assert api.guard_startup_check() is True
    assert api.get_guard_state(check_online=True)["licensed"] is True


def test_check_again_refuses_an_offline_cached_verdict(api, monkeypatch):
    monkeypatch.setattr(main_web.guard_pubkey, "is_configured", lambda: True)
    api.config.setdefault("licence", {})["require_online"] = True
    guard = FakeGuard({"licensed": True, "code": "ok", "online": "offline"})
    monkeypatch.setattr(api, "_guard", guard)
    state = api.check_guard()
    assert state["licensed"] is False
    assert state["trusted"] is False
    assert state["code"] == "offline"
    assert guard.refreshed == 1


def test_check_again_fails_closed_when_the_check_crashes(api, monkeypatch):
    guard = FakeGuard({"licensed": True, "code": "ok"})

    def explode():
        raise RuntimeError("offline")

    monkeypatch.setattr(guard, "refresh_online", explode)
    monkeypatch.setattr(api, "_guard", guard)
    state = api.check_guard()
    assert state["licensed"] is False


def test_deactivate_guard_clears_the_monitor(api, monkeypatch):
    guard = FakeGuard()
    monitor = GuardMonitor(guard)
    api._guard_monitor = monitor
    monkeypatch.setattr(api, "_guard", guard)
    assert api.deactivate_guard()["ok"] is True
    assert guard.deactivated == 1
    assert api._guard_monitor is None
