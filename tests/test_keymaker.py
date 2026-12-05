"""
tests/test_keymaker.py
======================

Tests for the separate KeyMaker admin tool (``keymaker/``).

Covered: RFC 8032 Ed25519 vectors, the licence-key format, the client database
(expiry rules, filters, rotations), signed licence records, the release
manifest, the git auto-commit isolation (only KeyMaker files may be staged) and
a full CLI smoke run.

No network, no real clock, no real private key: every test gets a temp home.
"""

from __future__ import annotations

import base64
import csv
import json
import re
import shutil
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from keymaker import cli, crypto, gitops, releases
from keymaker.store import ClientStore, KeyMakerError, normalize_device_id
from licence import crypto as licence_crypto

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

#: A fixed "today" so expiry tests are deterministic forever.
NOW = datetime(2026, 11, 9, 12, 0, 0)


def clock() -> datetime:
    return NOW


def make_store(tmp_path: Path, *, create_keypair: bool = True) -> ClientStore:
    return ClientStore(
        tmp_path / "keymaker", clock=clock, create_keypair=create_keypair
    )


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return result.stdout


def has_git() -> bool:
    return shutil.which("git") is not None


# ---------------------------------------------------------------------------
# Ed25519 - RFC 8032 test vectors
# ---------------------------------------------------------------------------

RFC_VECTORS = [
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        b"",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        b"\x72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
]


@pytest.mark.parametrize("seed_hex,public_hex,message,sig_hex", RFC_VECTORS)
def test_ed25519_rfc8032(seed_hex, public_hex, message, sig_hex):
    seed = bytes.fromhex(seed_hex)
    assert crypto.public_key(seed).hex() == public_hex
    signature = crypto.sign(seed, message)
    assert signature.hex() == sig_hex
    assert crypto.verify(bytes.fromhex(public_hex), message, signature)


def test_ed25519_rejects_tampering():
    seed = crypto.generate_seed()
    public = crypto.public_key(seed)
    signature = crypto.sign(seed, b"licence")
    assert not crypto.verify(public, b"licence!", signature)
    bad = bytearray(signature)
    bad[0] ^= 0x01
    assert not crypto.verify(public, b"licence", bytes(bad))
    assert not crypto.verify(public[:31], b"licence", signature)
    assert not crypto.verify(public, b"licence", signature[:63])


def test_ed25519_matches_cryptography_when_available():
    """Cross-check the hand-rolled code against a reference implementation."""
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    seed = crypto.generate_seed()
    public = crypto.public_key(seed)
    message = b"OrderCart cross-check"
    signature = crypto.sign(seed, message)

    private = Ed25519PrivateKey.from_private_bytes(seed)
    from cryptography.hazmat.primitives import serialization

    assert private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ) == public
    private.public_key().verify(signature, message)  # raises on mismatch
    assert crypto.verify(public, message, signature)


# ---------------------------------------------------------------------------
# Licence-key format
# ---------------------------------------------------------------------------


def test_generated_key_format():
    key = crypto.generate_key()
    assert crypto.KEY_RE.match(key)
    assert len(key) == 17
    assert crypto.normalize_key(key.lower().replace("-", " ")) == key


def test_key_hint_hides_the_rest():
    key = "OC-7K2Q-9XMP-4T6Z"
    assert crypto.key_hint(key) == "OC-****-****-4T6Z"
    assert crypto.hash_key(key) == crypto.hash_key(crypto.normalize_key(key))


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "OC-1234-5678-9012",          # 0 and 1 are not in the alphabet
        "OC-7K2Q-9XMP-4T",            # too short
        "XX-7K2Q-9XMP-4T6Z",          # wrong prefix after normalising
        "OC-7K2Q-9XMP-4T6ZU",
    ],
)
def test_bad_keys_are_rejected(bad):
    with pytest.raises(ValueError):
        crypto.normalize_key(bad)


def test_derived_keys_are_stable_and_versioned():
    seed = crypto.generate_seed()
    first = crypto.derive_key(seed, "c_abcd", 1)
    assert first == crypto.derive_key(seed, "c_abcd", 1)
    assert first != crypto.derive_key(seed, "c_abcd", 2)
    assert first != crypto.derive_key(seed, "c_abce", 1)
    assert crypto.KEY_RE.match(first)


# ---------------------------------------------------------------------------
# Store: creation, expiry, plans
# ---------------------------------------------------------------------------


def test_first_run_creates_keypair(tmp_path):
    home = tmp_path / "km"
    store = ClientStore(home, clock=clock)
    assert store.created_keypair
    assert (home / "private.key").exists()
    assert (home / "public.key").exists()
    assert len(store.public_key) == 32
    # A second open must reuse the same keypair, never rotate silently.
    again = ClientStore(home, clock=clock)
    assert not again.created_keypair
    assert again.public_key == store.public_key
    assert again.key_id == store.key_id


def test_public_key_file_is_commented_and_embeddable(tmp_path):
    store = make_store(tmp_path)
    text = store.public_key_path.read_text(encoding="ascii")
    assert text.startswith("#")
    payload = "".join(
        line for line in text.splitlines() if line and not line.startswith("#")
    )
    assert base64.b64decode(payload) == store.public_key


def test_add_client_stores_hash_not_plain_key(tmp_path):
    store = make_store(tmp_path)
    client, key = store.add_client(
        "Priya Sharma", contact="+91 98765 43210", plan="monthly"
    )

    assert crypto.KEY_RE.match(key)
    assert client.key_hash == crypto.hash_key(key)
    assert client.key_hint.endswith(key[-4:])
    assert client.created_at == "2026-11-09 12:00:00"
    assert client.expires_at == "2026-12-09"          # +1 calendar month
    assert client.status == "active"

    raw = store.clients_path.read_text(encoding="utf-8")
    assert key not in raw                              # never persisted
    assert client.key_hash in raw
    assert "private.key" not in raw


def test_plan_terms(tmp_path):
    store = make_store(tmp_path)
    monthly, _ = store.add_client("M", plan="monthly")
    yearly, _ = store.add_client("Y", plan="yearly")
    lifetime, _ = store.add_client("L", plan="lifetime")
    assert monthly.expires_at == "2026-12-09"
    assert yearly.expires_at == "2027-11-09"
    assert lifetime.expires_at == ""
    assert store.days_left(monthly) == 30
    assert store.days_left(lifetime) is None


def test_add_client_without_key_then_issue(tmp_path):
    store = make_store(tmp_path)
    client, key = store.add_client("No Key", with_key=False)
    assert key is None and client.key_hash == ""

    client, key = store.generate_key(client.id)
    assert crypto.KEY_RE.match(key)
    assert client.key_hash == crypto.hash_key(key)


def test_invalid_plan_and_empty_name(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(KeyMakerError):
        store.add_client("X", plan="weekly")
    with pytest.raises(KeyMakerError):
        store.add_client("   ")


# ---------------------------------------------------------------------------
# Store: status, filters, lookup
# ---------------------------------------------------------------------------


def test_expiry_is_derived(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Late", expires_at="2026-11-08")
    assert client.status == "expired"
    assert store.effective_status(client) == "expired"
    assert store.days_left(client) == -1


def test_revoke_and_restore(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya")

    store.revoke(client.id, reason="chargeback")
    assert client.status == "revoked"
    assert "chargeback" in client.notes

    store.restore(client.id)
    assert client.status == "active"
    assert store.effective_status(client) == "active"

    # restoring an overdue licence comes back as expired, not active
    late, _ = store.add_client("Late", expires_at="2026-01-01")
    store.revoke(late.id)
    store.restore(late.id)
    assert late.status == "expired"


def test_extend_from_today_and_from_existing_expiry(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya")               # 2026-12-09
    _, expiry = store.extend(client.id, days=30)
    assert expiry == "2027-01-08"                       # base = existing expiry

    fresh, _ = store.add_client("New", expires_at="2026-11-01")
    store.extend(fresh.id, days=10)
    assert fresh.expires_at == "2026-11-19"             # base = today


def test_extend_months_and_until(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya", plan="monthly")
    _, expiry = store.extend(client.id, months=2)
    assert expiry == "2027-02-09"
    _, expiry = store.extend(client.id, until="2027-06-30")
    assert expiry == "2027-06-30"


def test_extend_validation(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya")
    with pytest.raises(KeyMakerError):
        store.extend(client.id, days=0)
    with pytest.raises(KeyMakerError):
        store.extend(client.id, until="2020-01-01")


def test_lifetime_is_never_extended_by_accident(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Life", plan="lifetime")
    with pytest.raises(KeyMakerError):
        store.extend(client.id)
    with pytest.raises(KeyMakerError):
        store.extend(client.id, until="2030-01-01")   # needs --plan to downgrade

    _, expiry = store.extend(client.id, plan="monthly")
    assert expiry == "2026-12-09"
    assert client.plan == "monthly"

    client, _ = store.add_client("Life 2", plan="lifetime")
    _, expiry = store.extend(client.id, plan="lifetime")
    assert expiry == "lifetime"
    assert client.expires_at == ""


def test_find_by_id_name_and_unique_partial(tmp_path):
    store = make_store(tmp_path)
    priya, _ = store.add_client("Priya Sharma", contact="98765")
    ravi, _ = store.add_client("Ravi Kumar")

    assert store.find(priya.id) is priya
    assert store.find("priya sharma") is priya
    assert store.find("RAVI") is ravi
    assert store.find("98765") is priya

    with pytest.raises(KeyMakerError):
        store.find("nobody")
    with pytest.raises(KeyMakerError):
        store.find("a")                                # matches several


def test_ambiguous_exact_name_is_refused(tmp_path):
    store = make_store(tmp_path)
    store.add_client("Same Name")
    store.add_client("Same Name")
    with pytest.raises(KeyMakerError) as excinfo:
        store.find("Same Name")
    assert "use the id" in str(excinfo.value)


def test_list_filters_and_expiring_window(tmp_path):
    store = make_store(tmp_path)
    store.add_client("Soon", expires_at="2026-11-12")
    store.add_client("Later", expires_at="2026-12-20")
    gone, _ = store.add_client("Gone", expires_at="2026-11-01")
    store.revoke(gone.id)

    assert {c.name for c in store.list_clients(status="active")} == {"Soon", "Later"}
    assert {c.name for c in store.list_clients(status="expired")} == set()
    assert {c.name for c in store.list_clients(status="revoked")} == {"Gone"}
    assert {c.name for c in store.list_clients(expiring=7)} == {"Soon"}
    assert store.expiring(7)[0].name == "Soon"

    summary = store.summary()
    assert summary == {
        "active": 2, "revoked": 1, "expired": 0, "total": 3, "expiring": 1
    }


def test_search_hits_contact_and_notes(tmp_path):
    store = make_store(tmp_path)
    store.add_client("Priya", contact="priya@example.com", notes="instagram lead")
    store.add_client("Ravi", contact="ravi@example.com")
    assert [c.name for c in store.search("priya@")] == ["Priya"]
    assert [c.name for c in store.search("instagram")] == ["Priya"]
    assert [c.name for c in store.search("example.com")] == ["Priya", "Ravi"]


# ---------------------------------------------------------------------------
# Store: key rotation, device reset, delete, CSV
# ---------------------------------------------------------------------------


def test_generate_key_rotates_and_invalidates(tmp_path):
    store = make_store(tmp_path)
    client, first = store.add_client("Priya")
    client, second = store.generate_key(client.id)
    assert first != second
    assert client.key_version == 2
    assert client.key_hash == crypto.hash_key(second)
    assert client.key_hash != crypto.hash_key(first)


def test_reset_device_and_optional_new_key(tmp_path):
    store = make_store(tmp_path)
    client, first = store.add_client("Priya", device_id="PC-1")

    store.reset_device(client.id)
    assert client.device_id == ""
    assert client.key_hash == crypto.hash_key(first)   # same key

    _, new_key = store.reset_device(client.id, new_key=True)
    assert new_key and new_key != first
    assert client.key_hash == crypto.hash_key(new_key)


def test_bind_device_after_issue(tmp_path, capsys):
    """A key issued without a device id can be bound later - no re-issue.

    ``add-client --device-id`` was the only way to set the binding, so a key
    that went out before the customer sent their device id stayed unbound
    forever (and one key could be activated on every PC).
    """
    home = str(tmp_path / "km")
    assert cli.main(["--home", home, "--no-git", "add-client", "Priya"]) == 0
    assert cli.main(["--home", home, "--no-git", "publish"]) == 0
    capsys.readouterr()

    assert cli.main(
        ["--home", home, "--no-git", "bind-device", "Priya", "d_0123456789abcdef"]
    ) == 0
    assert "d_0123456789abcdef" in capsys.readouterr().out

    store = ClientStore(Path(home), clock=clock)
    assert store.find("Priya").device_id == "d_0123456789abcdef"
    # …and the *published* list carries it, which is the only way the app can
    # tell this PC from the one the licence belongs to.
    entries = store.ledger_entries()
    assert [entry["device_id"] for entry in entries] == ["d_0123456789abcdef"]
    assert _ledger_devices(store) == {"d_0123456789abcdef"}

    # reset-device walks it back, so the key can be reused elsewhere.
    assert cli.main(["--home", home, "--no-git", "reset-device", "Priya"]) == 0
    assert _ledger_devices(ClientStore(Path(home), clock=clock)) == {""}


def test_bind_device_refuses_a_typo(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya")
    with pytest.raises(KeyMakerError):
        store.bind_device(client.id, "")
    with pytest.raises(KeyMakerError):
        store.bind_device(client.id, "two words here")


def test_normalize_device_id_forgives_a_sloppy_paste():
    """The seller copies the id out of a chat message; it must still bind."""
    assert normalize_device_id("  d_0123456789ABCDEF ") == "d_0123456789ABCDEF"
    assert normalize_device_id('"d_0123456789abcdef"') == "d_0123456789abcdef"
    assert normalize_device_id("Device ID: d_0123456789abcdef") == "d_0123456789abcdef"
    assert normalize_device_id("Device id:d_0123456789abcdef") == "d_0123456789abcdef"
    assert normalize_device_id("") == ""
    assert normalize_device_id(None) == ""


def test_add_client_binds_the_normalized_device(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya", device_id="Device ID: d_0123456789abcdef")
    assert client.device_id == "d_0123456789abcdef"


def test_delete_removes_record(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya")
    store.delete(client.id)
    assert store.clients == []
    with pytest.raises(KeyMakerError):
        store.find(client.id)


def test_export_csv_has_no_key_hashes(tmp_path):
    store = make_store(tmp_path)
    store.add_client("Priya Sharma", contact="98765", plan="yearly")
    path = store.export_csv(tmp_path / "out" / "clients.csv")

    text = path.read_text(encoding="utf-8-sig")
    assert "key_hash" not in text
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["name"] == "Priya Sharma"
    assert rows[0]["plan"] == "yearly"
    assert rows[0]["days_left"] == "365"


def test_atomic_save_leaves_no_temp_file(tmp_path):
    store = make_store(tmp_path)
    store.add_client("Priya")
    assert not (store.home / "clients.json.tmp").exists()


def test_corrupt_database_fails_cleanly(tmp_path):
    store = make_store(tmp_path)
    store.clients_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(KeyMakerError) as excinfo:
        store.load()
    assert "not valid JSON" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Signed licence records
# ---------------------------------------------------------------------------


def test_licence_record_verifies_and_binds_the_key(tmp_path):
    store = make_store(tmp_path)
    client, key = store.add_client("Priya", plan="yearly", device_id="PC-1")

    record = store.license_record(client.id)
    assert record["payload"]["key"] == key
    assert record["payload"]["expires_at"] == "2027-11-09"
    assert record["payload"]["device_id"] == "PC-1"

    ok, message = crypto.verify_license(store.public_key, record)
    assert ok and "valid" in message

    client, valid, notes = store.verify_client(client.id)
    assert valid
    assert any("valid" in note for note in notes)


def test_licence_record_rejects_tampering_and_wrong_key(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya")
    record = store.license_record(client.id)

    tampered = json.loads(json.dumps(record))
    tampered["payload"]["expires_at"] = "2099-01-01"
    ok, _ = crypto.verify_license(store.public_key, tampered)
    assert not ok

    other = crypto.public_key(crypto.generate_seed())
    ok, _ = crypto.verify_license(other, record)
    assert not ok


def test_licence_of_expired_client_is_valid_but_flagged(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("Priya", expires_at="2026-11-01")
    _, valid, notes = store.verify_client(client.id)
    assert valid                                    # signature is fine
    assert any("expired" in note for note in notes)


def test_licence_for_client_without_key_errors(tmp_path):
    store = make_store(tmp_path)
    client, _ = store.add_client("No Key", with_key=False)
    with pytest.raises(KeyMakerError):
        store.license_record(client.id)


# ---------------------------------------------------------------------------
# Release manifest
# ---------------------------------------------------------------------------


def test_release_manifest_has_checksum_and_url(tmp_path):
    binary = tmp_path / "OrderCart.exe"
    binary.write_bytes(b"fake-binary" * 100)

    manifest = releases.build_manifest(
        version="v1.2.0", file_path=binary, changelog="Faster OCR"
    )
    expected = releases.sha256_file(binary)

    assert manifest["version"] == "1.2.0"
    assert manifest["sha256"] == expected
    assert manifest["size"] == binary.stat().st_size
    assert manifest["file"] == "OrderCart.exe"
    assert manifest["download_url"].endswith("/v1.2.0/OrderCart.exe")
    assert manifest["changelog"] == "Faster OCR"
    assert manifest["released_at"].endswith("Z")

    target = releases.write_manifest(tmp_path / "version.json", manifest)
    assert json.loads(target.read_text(encoding="utf-8"))["sha256"] == expected


def test_release_validation(tmp_path):
    binary = tmp_path / "OrderCart.exe"
    binary.write_bytes(b"x")
    with pytest.raises(KeyMakerError):
        releases.build_manifest(version="1.2", file_path=binary)
    with pytest.raises(KeyMakerError):
        releases.build_manifest(version="1.2.0", file_path=tmp_path / "missing.exe")


def test_release_custom_url(tmp_path):
    binary = tmp_path / "OrderCart.exe"
    binary.write_bytes(b"x")
    manifest = releases.build_manifest(
        version="1.0.0", file_path=binary, url="https://cdn.example.com/app.exe"
    )
    assert manifest["download_url"] == "https://cdn.example.com/app.exe"


# ---------------------------------------------------------------------------
# Git integration
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not has_git(), reason="git is not installed")
def test_commit_only_touches_keymaker_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / ".gitignore").write_text("keymaker/private.key\n", encoding="utf-8")
    (repo / "unrelated.txt").write_text("original\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "initial")

    # A dirty file that must stay out of the licence commit.
    (repo / "unrelated.txt").write_text("local work in progress\n", encoding="utf-8")

    store = ClientStore(repo / "keymaker", clock=clock)
    client, _ = store.add_client("Priya")

    result = gitops.commit(store.home, [store.clients_path], "Add client: Priya")
    assert result.ok and not result.skipped

    subject = git(repo, "log", "-1", "--pretty=%s").strip()
    assert subject == "Add client: Priya"
    changed = [
        line for line in git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
        if line.strip()
    ]
    assert changed == ["keymaker/clients.json"]
    assert "local work in progress" in (repo / "unrelated.txt").read_text()

    tracked = git(repo, "ls-files").splitlines()
    assert "keymaker/clients.json" in tracked
    assert "keymaker/private.key" not in tracked


@pytest.mark.skipif(not has_git(), reason="git is not installed")
def test_commit_skips_when_nothing_changed(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    store = ClientStore(repo / "keymaker", clock=clock)
    store.add_client("Priya")
    first = gitops.commit(store.home, [store.clients_path], "Add client: Priya")
    assert first.ok and not first.skipped

    second = gitops.commit(store.home, [store.clients_path], "Add client: Priya")
    assert second.ok and second.skipped


def test_commit_outside_a_repo_is_skipped(tmp_path):
    store = make_store(tmp_path)
    result = gitops.commit(store.home, [store.clients_path], "Add client: X")
    assert result.ok and result.skipped


# ---------------------------------------------------------------------------
# "is the licence list actually on the internet?"
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not has_git(), reason="git is not installed")
def test_ahead_counts_the_commits_a_customer_cannot_see(tmp_path):
    """The ledger only reaches a customer through ``git push``.

    A key that was issued in a commit still sitting on the seller's disk is
    answered with *"that licence key is not in the seller's list"* - the exact
    support question this counter exists to prevent.
    """
    origin = tmp_path / "origin.git"
    origin.mkdir()
    git(origin, "init", "-q", "--bare")

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    git(repo, "remote", "add", "origin", str(origin))

    store = ClientStore(repo / "keymaker", clock=clock)
    store.ensure_keypair()
    store.publish_ledger()
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "initial")
    git(repo, "push", "-q", "-u", "origin", "HEAD")

    # Everything is pushed: nothing is invisible to a customer.
    assert gitops.ahead(store.home, [store.ledger_path]) == 0

    # A new client is committed but the push is skipped - the dangerous state.
    store.add_client("Priya")
    store.publish_ledger()
    committed = gitops.commit(
        store.home, [store.clients_path, store.ledger_path], "Add client: Priya"
    )
    assert committed.ok and not committed.skipped
    assert gitops.ahead(store.home, [store.ledger_path]) == 1

    gitops.push(store.home)
    assert gitops.ahead(store.home, [store.ledger_path]) == 0


def test_ahead_is_unknown_outside_a_repo(tmp_path):
    """No repository, no answer - and never an exception (it only drives a hint)."""
    store = make_store(tmp_path)
    store.publish_ledger()
    assert gitops.ahead(store.home, [store.ledger_path]) is None


def test_message_is_single_line_and_bounded():
    assert gitops._clean_message("Revoked:  Priya\nSharma") == "Revoked: Priya Sharma"
    assert len(gitops._clean_message("x" * 200)) <= 72


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_end_to_end(tmp_path, capsys):
    home = str(tmp_path / "km")

    assert cli.main(["--home", home, "--no-git", "init"]) == 0
    capsys.readouterr()

    assert cli.main([
        "--home", home, "--no-git",
        "add-client", "Priya Sharma",
        "--contact", "98765 43210",
        "--plan", "monthly",
    ]) == 0
    added = capsys.readouterr().out
    key = re.search(r"OC-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}", added)
    assert key, added
    plain = key.group(0)

    stored = json.loads((tmp_path / "km" / "clients.json").read_text(encoding="utf-8"))
    assert plain not in json.dumps(stored)
    assert stored["clients"][0]["key_hash"] == crypto.hash_key(plain)

    # list shows the hint, never the full key
    assert cli.main(["--home", home, "--no-git", "list"]) == 0
    listed = capsys.readouterr().out
    assert plain not in listed
    assert crypto.key_hint(plain) in listed

    # expiring alerts (created today, so not within 7 days)
    assert cli.main(["--home", home, "alerts", "--no-git"]) == 0
    assert "No licences expire" in capsys.readouterr().out

    # extend, then the 7-day alert fires
    soon = (date.today() + timedelta(days=5)).isoformat()
    assert cli.main([
        "--home", home, "--no-git", "extend", "Priya", "--until", soon,
    ]) == 0
    capsys.readouterr()
    assert cli.main(["--home", home, "list", "--no-git"]) == 0
    assert "expire within 7 days" in capsys.readouterr().out

    # revoke / restore / export
    assert cli.main(["--home", home, "--no-git", "revoke", "Priya", "--reason", "test"]) == 0
    assert cli.main(["--home", home, "--no-git", "restore", "Priya"]) == 0
    assert cli.main(["--home", home, "--no-git", "export-csv", "--out",
                     str(tmp_path / "clients.csv")]) == 0
    assert (tmp_path / "clients.csv").exists()
    capsys.readouterr()

    assert cli.main(["--home", home, "--no-git", "delete", "Priya", "--yes"]) == 0
    assert json.loads((tmp_path / "km" / "clients.json").read_text(encoding="utf-8"))["clients"] == []


def test_cli_errors_are_clean(tmp_path, capsys):
    home = str(tmp_path / "km")
    assert cli.main(["--home", home, "--no-git", "revoke", "nobody"]) == 2
    assert "no client matches" in capsys.readouterr().err
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--home", home, "--no-git", "bogus-command"])
    assert excinfo.value.code == 2


def test_cli_license_and_verify(tmp_path, capsys):
    home = str(tmp_path / "km")
    assert cli.main(["--home", home, "--no-git", "add-client", "Priya"]) == 0
    capsys.readouterr()

    assert cli.main(["--home", home, "verify", "Priya", "--no-git"]) == 0
    assert "VALID" in capsys.readouterr().out

    target = tmp_path / "priya.license.json"
    assert cli.main([
        "--home", home, "license", "Priya", "--out", str(target), "--no-git",
    ]) == 0
    assert target.exists()
    record = json.loads(target.read_text(encoding="utf-8"))
    assert record["payload"]["name"] == "Priya"


def test_cli_subcommand_flags_override_top_level(tmp_path):
    """`--home` after the subcommand must win over the top-level default."""
    home = str(tmp_path / "km")
    assert cli.main(["list", "--home", home, "--no-git"]) == 0
    assert (tmp_path / "km" / "public.key").exists()


def test_cli_release_writes_manifest(tmp_path, capsys):
    home = str(tmp_path / "km")
    binary = tmp_path / "OrderCart.exe"
    binary.write_bytes(b"build")

    assert cli.main([
        "--home", home, "--no-git", "release",
        "--version", "1.2.0", "--file", str(binary),
        "--changelog", "Fixes",
    ]) == 0
    manifest = json.loads((tmp_path / "km" / "version.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.2.0"
    assert manifest["sha256"] == releases.sha256_file(binary)
    assert manifest["changelog"] == "Fixes"


# ---------------------------------------------------------------------------
# The published ledger must never go stale
# ---------------------------------------------------------------------------


def _ledger_statuses(store: ClientStore) -> set:
    """The statuses in the signed ``licenses.json``, as the app would read them."""
    document = json.loads(store.ledger_path.read_text(encoding="utf-8"))
    ok, reason, entries = licence_crypto.verify_ledger(store.public_key, document)
    assert ok, f"the refreshed ledger must still verify: {reason}"
    return {str(entry.get("status") or "") for entry in entries.values()}


def _ledger_devices(store: ClientStore) -> set:
    """The ``device_id`` values in the signed ``licenses.json``.

    The app compares this with its own device id, so it has to be *in* the
    signed payload - a binding that only lived in ``clients.json`` never
    reached the customer.
    """
    document = json.loads(store.ledger_path.read_text(encoding="utf-8"))
    ok, reason, entries = licence_crypto.verify_ledger(store.public_key, document)
    assert ok, f"the refreshed ledger must still verify: {reason}"
    return {str(entry.get("device_id") or "") for entry in entries.values()}


def test_revoke_refreshes_the_published_ledger(tmp_path, capsys):
    """A revocation has to reach ``licenses.json``, not just ``clients.json``.

    The customer's app never reads ``clients.json`` - the signed ledger is the
    only thing it downloads.  So a ``revoke`` that rewrote the client file alone
    left the published list saying *active* and the key kept working on every
    machine.  ``_after_change`` now re-signs the existing ledger on every
    mutation, and this pins that.
    """
    home = str(tmp_path / "km")
    assert cli.main(["--home", home, "--no-git", "add-client", "Priya"]) == 0
    assert cli.main(["--home", home, "--no-git", "publish"]) == 0
    capsys.readouterr()

    store = ClientStore(Path(home), clock=clock)
    assert _ledger_statuses(store) == {"active"}

    # One command, and the *published* answer changes with it.
    assert cli.main(["--home", home, "--no-git", "revoke", "Priya"]) == 0
    assert _ledger_statuses(store) == {"revoked"}

    # …and restoring has to walk the same path back.
    assert cli.main(["--home", home, "--no-git", "restore", "Priya"]) == 0
    assert _ledger_statuses(store) == {"active"}


def test_a_mutation_never_publishes_a_ledger_that_was_never_published(
    tmp_path, capsys
):
    """No ledger yet means the seller has not opted into the online check.

    ``_after_change`` refreshes an *existing* file only: creating one here would
    silently switch a local-only install over to the online check.
    """
    home = str(tmp_path / "km")
    assert cli.main(["--home", home, "--no-git", "add-client", "Priya"]) == 0
    assert cli.main(["--home", home, "--no-git", "revoke", "Priya"]) == 0
    capsys.readouterr()

    store = ClientStore(Path(home), clock=clock)
    assert not store.ledger_path.exists()


def test_refresh_ledger_is_a_no_op_before_the_first_publish(tmp_path):
    """``refresh_ledger()`` reports "nothing to do" instead of creating a file."""
    store = make_store(tmp_path)
    store.add_client("Priya")
    assert store.refresh_ledger() is None
    assert not store.ledger_path.exists()

    # Once published it re-signs in place, and stays verifiable.
    store.publish_ledger()
    assert _ledger_statuses(store) == {"active"}
    store.revoke("Priya")
    refreshed = store.refresh_ledger()
    assert refreshed == store.ledger_path
    assert _ledger_statuses(store) == {"revoked"}


def test_the_seller_window_re_signs_the_ledger_too(tmp_path, monkeypatch):
    """The GUI has its own commit funnel - it must refresh the ledger as well.

    ``KeyMakerApp._commit`` staged ``clients.json`` alone, so a ``Revoke``
    clicked in the seller window left ``licenses.json`` saying *active* and every
    customer kept working.  The CLI funnel was fixed first; this pins the
    parallel GUI path, plus the fact that the ledger is *staged* with the data
    file so a push can never carry the stale copy.
    """
    from keymaker import gui

    store = make_store(tmp_path)
    store.add_client("Priya")
    store.publish_ledger()
    store.revoke("Priya")

    staged: list = []

    class _Result:
        ok = True
        skipped = False
        detail = ""

    def fake_commit(home, paths, message):
        staged.extend(Path(p) for p in paths)
        return _Result()

    monkeypatch.setattr(gui.gitops, "commit", fake_commit)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: False)

    class _Window:
        # Borrow the real methods; never build a tkinter window in a test.
        _commit = gui.KeyMakerApp._commit
        _warn_if_unpushed = gui.KeyMakerApp._warn_if_unpushed

        def refresh(self) -> None:
            pass

    window = _Window()
    window.store = store
    window.enable_git = True
    window._commit("Revoked: Priya")

    assert store.clients_path in staged
    assert store.ledger_path in staged
    assert _ledger_statuses(store) == {"revoked"}
