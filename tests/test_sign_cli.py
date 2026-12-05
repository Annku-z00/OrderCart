"""
tests/test_sign_cli.py
======================

The seller's signer (``admin_keymaker/sign_cli.py``) against a real RSA key.

What is pinned here
-------------------
* **Expiry.**  ``lifetime`` / ``forever`` / ``never`` all resolve to
  ``msguard.ledger.LIFETIME`` (the constant the ledger actually has), and the
  date presets / explicit dates normalize to ``YYYY-MM-DD``.
* **A rebind needs the plain key.**  Re-signing a published row requires the
  key in ``keys.local.json``; without it ``generate`` refuses *before* writing
  anything, and the customer is told to delete the row instead of silently
  getting a second licence.
* **A revoke must bite.**  When a matched row has no plain key the command
  aborts without touching ``licenses.json`` (carrying it over *active* would
  answer "ok" while the customer keeps working), while an unmatched keyless
  row is still carried over untouched.

Everything is local: the RSA pair is generated once per module and
``sign_cli._load_private_key`` is replaced with it, so no real ``private.pem``
is read and no network is used.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from admin_keymaker import sign_cli
from msguard import keyfmt, ledger, rsa

PC_A = "a" * 64
PC_B = "b" * 64


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def keypair():
    """One RSA-2048 pair for the whole module (keygen is the slow part)."""
    private, public = rsa.new_keypair(2048)
    return private, public


@pytest.fixture()
def signing_key(keypair, monkeypatch):
    """Make ``sign_cli`` sign with the fixture key instead of private.pem."""
    private, _public = keypair
    monkeypatch.setattr(sign_cli, "_load_private_key", lambda: private)
    return private


def make_row(key, *, pc=PC_A, customer="Priya Sharma", expiry="2030-01-01",
             status=ledger.STATUS_ACTIVE):
    return ledger.LedgerRow(
        license_key=key,
        pc_id=pc,
        customer=customer,
        expiry=expiry,
        status=status,
        issued_at="2026-12-01T00:00:00Z",
    )


def seed(private, path, rows):
    """Write a signed ledger at ``path`` and return the rows as built."""
    document = ledger.build_document(private, rows)
    path.write_text(ledger.dumps(document), encoding="utf-8")
    return rows


def write_keys(path, mapping):
    """Write ``keys.local.json`` beside the ledger at ``path``."""
    target = path.parent / "keys.local.json"
    target.write_text(json.dumps(mapping), encoding="utf-8")
    return target


def keys_path(path):
    return path.parent / "keys.local.json"


# ---------------------------------------------------------------------------
# S1: lifetime presets
# ---------------------------------------------------------------------------
def test_lifetime_presets_resolve_to_the_ledger_constant():
    assert ledger.LIFETIME == "lifetime"
    for preset in ("lifetime", "forever", "never", "Lifetime", " NEVER "):
        assert sign_cli._resolve_expiry({"preset": preset}) == ledger.LIFETIME


# ---------------------------------------------------------------------------
# S2: date presets and explicit expiry
# ---------------------------------------------------------------------------
def test_date_presets_and_explicit_expiry_normalize():
    today = date.today()
    assert sign_cli._resolve_expiry({"preset": "1month"}) == (
        today + timedelta(days=31)
    ).isoformat()
    assert sign_cli._resolve_expiry({"preset": "3months"}) == (
        today + timedelta(days=93)
    ).isoformat()
    assert sign_cli._resolve_expiry({"preset": "1year"}) == (
        today + timedelta(days=366)
    ).isoformat()

    # An explicit date (preset absent or "none") is normalized to YYYY-MM-DD.
    assert sign_cli._resolve_expiry({"expiry": "31/12/2030"}) == "2030-12-31"
    assert sign_cli._resolve_expiry(
        {"preset": "none", "expiry": "31-12-2030"}
    ) == "2030-12-31"
    assert sign_cli._resolve_expiry(
        {"preset": "none", "expiry": "2030-12-31"}
    ) == "2030-12-31"
    # An empty date falls back to today rather than an unsigned blank.
    assert sign_cli._resolve_expiry({"preset": "none", "expiry": ""}) == (
        today.isoformat()
    )


# ---------------------------------------------------------------------------
# S3: rebind without a plain key fails fast
# ---------------------------------------------------------------------------
def test_rebind_without_a_plain_key_writes_nothing(tmp_path, signing_key, capsys):
    private = signing_key
    path = tmp_path / "licenses.json"
    key = keyfmt.new_key()
    row = make_row(key)
    seed(private, path, [row])
    before = path.read_bytes()

    with pytest.raises(SystemExit):
        sign_cli._cmd_generate({
            "customer": "Priya Sharma",
            "pc_id": PC_B,
            "preset": "lifetime",
            "path": str(path),
            "rebind": True,
        })

    captured = capsys.readouterr()
    assert "Priya Sharma" in captured.err
    assert row.key_hash in captured.err
    assert "Delete" in captured.err
    assert path.read_bytes() == before
    assert not keys_path(path).exists()


# ---------------------------------------------------------------------------
# S3b: rebind is refused when an *active* keyless row survives a plain-key row
# ---------------------------------------------------------------------------
def test_rebind_with_plain_then_active_keyless_row_fails(
    tmp_path, signing_key, capsys
):
    """A plain-key row must not hide a later keyless row of the same customer.

    The old scan stopped at the first plain-key match, so a following keyless
    row stayed out of the guard and the publish loop carried it over **active**
    - a duplicate live licence.  The scan must look at every matching row.
    """
    private = signing_key
    path = tmp_path / "licenses.json"
    plain_key = keyfmt.new_key()
    keyless_key = keyfmt.new_key()
    plain_row = make_row(plain_key, customer="Priya Sharma")
    keyless_row = make_row(keyless_key, customer="Priya Sharma", pc=PC_B)
    seed(private, path, [plain_row, keyless_row])
    write_keys(path, {plain_row.key_hash: plain_key})   # the second row is keyless
    before = path.read_bytes()

    with pytest.raises(SystemExit):
        sign_cli._cmd_generate({
            "customer": "Priya Sharma",
            "pc_id": PC_B,
            "preset": "lifetime",
            "path": str(path),
            "rebind": True,
        })

    captured = capsys.readouterr()
    assert "Priya Sharma" in captured.err
    assert keyless_row.key_hash in captured.err
    assert "Delete" in captured.err
    assert path.read_bytes() == before


def test_rebind_with_keyless_then_plain_row_fails(
    tmp_path, signing_key, capsys
):
    """The reversed order - keyless first, plain second - must fail too."""
    private = signing_key
    path = tmp_path / "licenses.json"
    plain_key = keyfmt.new_key()
    keyless_key = keyfmt.new_key()
    keyless_row = make_row(keyless_key, customer="Priya Sharma", pc=PC_B)
    plain_row = make_row(plain_key, customer="Priya Sharma")
    seed(private, path, [keyless_row, plain_row])
    write_keys(path, {plain_row.key_hash: plain_key})
    before = path.read_bytes()

    with pytest.raises(SystemExit):
        sign_cli._cmd_generate({
            "customer": "Priya Sharma",
            "pc_id": PC_B,
            "preset": "lifetime",
            "path": str(path),
            "rebind": True,
        })

    captured = capsys.readouterr()
    assert "Priya Sharma" in captured.err
    assert keyless_row.key_hash in captured.err
    assert "Delete" in captured.err
    assert path.read_bytes() == before


def test_rebind_allows_a_revoked_keyless_row(tmp_path, signing_key):
    """A keyless row that is already revoked is safe to carry over.

    It carries no live licence, so it must not block the rebind; the plain key
    is reissued in place and exactly one active row remains.
    """
    private = signing_key
    path = tmp_path / "licenses.json"
    plain_key = keyfmt.new_key()
    revoked_key = keyfmt.new_key()
    plain_row = make_row(plain_key, customer="Priya Sharma")
    revoked_row = make_row(
        revoked_key, customer="Priya Sharma", pc=PC_B,
        status=ledger.STATUS_REVOKED,
    )
    seed(private, path, [plain_row, revoked_row])
    write_keys(path, {plain_row.key_hash: plain_key})
    expected_revoked = revoked_row.to_dict()

    result = sign_cli._cmd_generate({
        "customer": "Priya Sharma",
        "pc_id": PC_B,
        "preset": "1year",
        "path": str(path),
        "rebind": True,
    })
    assert result["ok"] is True
    assert result["key"] == plain_key
    assert result["rows"] == 2

    document = ledger.loads(path.read_text(encoding="utf-8"))
    assert ledger.verify_document(private.public, document)[0]
    rows = {item["key_hash"]: item for item in document["rows"]}
    # The revoked keyless row is carried over byte-for-byte.
    assert rows[revoked_row.key_hash] == expected_revoked
    # The plain key is reissued in place: active, bound to the new PC.
    reissued = rows[plain_row.key_hash]
    assert reissued["status"] == ledger.STATUS_ACTIVE
    assert reissued["pc_id"] == PC_B
    assert ledger.verify_row(private.public, reissued, plain_key)[0]
    # Exactly one active row - no duplicate live licence was added.
    active = [item for item in document["rows"]
              if item["status"] == ledger.STATUS_ACTIVE]
    assert len(active) == 1


# ---------------------------------------------------------------------------
# S4: rebind with a plain key reissues in place
# ---------------------------------------------------------------------------
def test_rebind_with_a_plain_key_reissues_in_place(tmp_path, signing_key):
    private = signing_key
    path = tmp_path / "licenses.json"
    key = keyfmt.new_key()
    row = make_row(key)
    seed(private, path, [row])
    write_keys(path, {row.key_hash: key})

    result = sign_cli._cmd_generate({
        "customer": "Priya Sharma",
        "pc_id": PC_B,
        "preset": "1year",
        "path": str(path),
        "rebind": True,
    })
    assert result["ok"] is True
    assert result["key"] == key
    assert result["rows"] == 1

    document = ledger.loads(path.read_text(encoding="utf-8"))
    assert len(document["rows"]) == 1
    published = document["rows"][0]
    assert published["key_hash"] == row.key_hash
    assert published["pc_id"] == PC_B
    assert published["customer"] == "Priya Sharma"
    assert published["expiry"] == result["expiry"]
    assert ledger.verify_document(private.public, document)[0]
    assert ledger.verify_row(private.public, published, key)[0]


# ---------------------------------------------------------------------------
# S5: revoke aborts on a matched row with no plain key
# ---------------------------------------------------------------------------
def test_revoke_aborts_when_a_matched_row_has_no_plain_key(
    tmp_path, signing_key, capsys
):
    private = signing_key
    path = tmp_path / "licenses.json"
    key = keyfmt.new_key()
    row = make_row(key)
    seed(private, path, [row])
    before = path.read_bytes()

    with pytest.raises(SystemExit):
        sign_cli._cmd_revoke({"match": "Priya Sharma", "path": str(path)})

    captured = capsys.readouterr()
    assert "Priya Sharma" in captured.err
    assert row.key_hash in captured.err
    assert "no licence matched" not in captured.err
    assert path.read_bytes() == before
    assert not keys_path(path).exists()


# ---------------------------------------------------------------------------
# S6: revoke still revokes a row with a plain key
# ---------------------------------------------------------------------------
def test_revoke_revokes_a_row_with_a_plain_key(tmp_path, signing_key):
    private = signing_key
    path = tmp_path / "licenses.json"
    key = keyfmt.new_key()
    row = make_row(key)
    seed(private, path, [row])
    write_keys(path, {row.key_hash: key})

    result = sign_cli._cmd_revoke({"match": keyfmt.key_hint(key), "path": str(path)})
    assert result["ok"] is True
    assert result["revoked"] == 1
    assert result["rows"] == 1

    document = ledger.loads(path.read_text(encoding="utf-8"))
    assert ledger.verify_document(private.public, document)[0]
    published = document["rows"][0]
    assert published["status"] == ledger.STATUS_REVOKED
    assert ledger.verify_row(private.public, published, key)[0]


# ---------------------------------------------------------------------------
# S7: an unmatched keyless row is carried over untouched
# ---------------------------------------------------------------------------
def test_revoke_carries_an_unmatched_keyless_row_over_unchanged(
    tmp_path, signing_key
):
    private = signing_key
    path = tmp_path / "licenses.json"
    key = keyfmt.new_key()
    other = keyfmt.new_key()
    target = make_row(key, customer="Priya Sharma")
    stranger = make_row(other, customer="Ravi Kumar", pc=PC_B)
    seed(private, path, [target, stranger])
    write_keys(path, {target.key_hash: key})       # the stranger has no plain key
    expected_stranger = stranger.to_dict()

    result = sign_cli._cmd_revoke({"match": "Priya Sharma", "path": str(path)})
    assert result["ok"] is True
    assert result["revoked"] == 1
    assert result["rows"] == 2

    document = ledger.loads(path.read_text(encoding="utf-8"))
    assert ledger.verify_document(private.public, document)[0]
    rows = {item["key_hash"]: item for item in document["rows"]}
    assert rows[stranger.key_hash] == expected_stranger
    assert rows[target.key_hash]["status"] == ledger.STATUS_REVOKED


# ---------------------------------------------------------------------------
# S8: generate with the lifetime preset publishes "lifetime"
# ---------------------------------------------------------------------------
def test_generate_with_lifetime_preset(tmp_path, signing_key):
    private = signing_key
    path = tmp_path / "licenses.json"

    result = sign_cli._cmd_generate({
        "customer": "New Customer",
        "pc_id": PC_A,
        "preset": "lifetime",
        "path": str(path),
    })
    assert result["ok"] is True
    assert result["expiry"] == "lifetime"
    assert result["rows"] == 1

    document = ledger.loads(path.read_text(encoding="utf-8"))
    assert document["rows"][0]["expiry"] == "lifetime"
    assert document["rows"][0]["customer"] == "New Customer"
    assert ledger.verify_document(private.public, document)[0]
    assert ledger.verify_row(private.public, document["rows"][0], result["key"])[0]

    stored = json.loads(keys_path(path).read_text(encoding="utf-8"))
    assert stored[keyfmt.key_hash(result["key"])] == result["key"]
