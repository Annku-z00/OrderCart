"""Runtime anti-tamper: asset manifest + debugger check.

The rules a shipped build must follow:

* a **source** checkout is never checked (the developer is the debugger);
* a missing manifest in a shipped build **fails closed** (the pipeline always
  writes one, so its absence means the protection was removed);
* a manifest that does not pin the security units fails closed too;
* a changed **critical** file (licence / guard) stops the start;
* a changed **UI** file is logged but never bricks a paying customer - an
  antivirus that rewrites a byte must not stop an order run;
* the support escapes (``ORDERCART_ALLOW_DEBUGGER`` /
  ``ORDERCART_SKIP_INTEGRITY``) are honoured.
"""

from __future__ import annotations

import json
import shutil

import pytest

import integrity


A_JS = "function appendLog(text) { return text; }\n"
B_CSS = "body { color: #fff; }\n"

#: One compiled unit per ``REQUIRED_CRITICAL`` entry, the shape the release
#: pipeline pins (``_internal/client_guard.cp312-win_amd64.pyd``).
UNIT_FILES = tuple(f"units/{unit}.pyd" for unit in integrity.REQUIRED_CRITICAL)
EXPECTED_CHECKED = 3 + len(UNIT_FILES)


def _app(tmp_path, *, critical=None):
    """A tiny fake install: ui/, a guard file and one unit per security unit."""
    if critical is None:
        critical = integrity.REQUIRED_CRITICAL
    app = tmp_path / "app"
    (app / "ui").mkdir(parents=True)
    (app / "ui" / "app.js").write_text(A_JS, encoding="utf-8")
    (app / "ui" / "style.css").write_text(B_CSS, encoding="utf-8")
    (app / "client_guard").mkdir()
    (app / "client_guard" / "verifier.py").write_text("X = 1\n", encoding="utf-8")
    (app / "units").mkdir()
    for rel in UNIT_FILES:
        (app / rel).write_text(f"# {rel}\n", encoding="utf-8")
    manifest = integrity.build_manifest(
        str(app),
        version="2.3.0",
        critical=list(critical),
        patterns=("ui",),
        also=("client_guard/verifier.py",) + UNIT_FILES,
    )
    integrity.write_manifest(str(app), manifest)
    return app


@pytest.fixture(autouse=True)
def _no_debugger(monkeypatch):
    monkeypatch.setattr(integrity, "debugger_present", lambda: False)


@pytest.fixture(autouse=True)
def _sign_manifests(tmp_path, monkeypatch):
    """Sign every manifest the fixture builds (Layer 4).

    A shipped build refuses an unsigned manifest, so the test install must
    carry a real signature.  A throwaway key is generated once and the
    embedded-key accessor is pointed at its public half; the manifest bytes
    are signed with the matching private half, exactly like the release
    pipeline does.
    """
    import base64

    from msguard import rsa

    private, public = rsa.new_keypair(2048)
    from client_guard import pubkey

    monkeypatch.setattr(pubkey, "public_key", lambda: public)

    original_write = integrity.write_manifest

    def signed_write(app_dir, manifest):
        path = original_write(app_dir, manifest)
        with open(path, "rb") as handle:
            data = handle.read()
        signature = base64.b64encode(rsa.sign(private, data)).decode("ascii")
        with open(path + ".sig", "w", encoding="ascii") as handle:
            handle.write(signature + "\n")
        return path

    monkeypatch.setattr(integrity, "write_manifest", signed_write)
    return private


# ---------------------------------------------------------------------------
# manifest building / verifying
# ---------------------------------------------------------------------------
def test_manifest_lists_every_ui_file_with_a_hash(tmp_path):
    app = _app(tmp_path)
    manifest = integrity.load_manifest(str(app))

    assert manifest is not None
    assert manifest["version"] == "2.3.0"
    assert manifest["algorithm"] == "sha256"
    assert {"ui/app.js", "ui/style.css", "client_guard/verifier.py"} <= set(
        manifest["files"]
    )
    assert set(UNIT_FILES) <= set(manifest["files"])
    assert manifest["files"]["ui/app.js"] == integrity.sha256_file(
        str(app / "ui" / "app.js")
    )


def test_missing_manifest_is_not_an_error(tmp_path):
    assert integrity.load_manifest(str(tmp_path)) is None


def test_a_corrupt_manifest_is_ignored(tmp_path):
    (tmp_path / integrity.MANIFEST_NAME).write_text("{not json", encoding="utf-8")
    assert integrity.load_manifest(str(tmp_path)) is None


def test_verify_reports_a_changed_file(tmp_path):
    app = _app(tmp_path)
    manifest = integrity.load_manifest(str(app))
    (app / "ui" / "app.js").write_text("tampered\n", encoding="utf-8")

    mismatches, critical, checked = integrity.verify_manifest(manifest, str(app))

    assert checked == EXPECTED_CHECKED
    assert mismatches == ["ui/app.js"]
    assert critical == []


def test_verify_counts_a_deleted_file_as_a_mismatch(tmp_path):
    app = _app(tmp_path)
    manifest = integrity.load_manifest(str(app))
    (app / "ui" / "style.css").unlink()

    mismatches, _critical, _checked = integrity.verify_manifest(manifest, str(app))

    assert mismatches == ["ui/style.css (missing)"]


def test_large_files_are_not_pinned(tmp_path, monkeypatch):
    app = _app(tmp_path)
    manifest = integrity.build_manifest(
        str(app), patterns=("ui",), max_bytes=10
    )
    assert manifest["files"] == {}


# ---------------------------------------------------------------------------
# preflight verdict
# ---------------------------------------------------------------------------
def test_source_run_is_skipped(tmp_path):
    verdict = integrity.preflight(str(tmp_path), frozen=False)

    assert verdict["ok"] is True
    assert "not a shipped build" in verdict["skipped"]
    assert "skipped" in integrity.describe(verdict)


def test_shipped_build_without_a_manifest_fails_closed(tmp_path):
    verdict = integrity.preflight(str(tmp_path), frozen=True)

    assert verdict["ok"] is False
    assert verdict["missing_manifest"] is True
    assert "asset_manifest.json is missing" in integrity.describe(verdict)


def test_a_manifest_without_the_security_units_fails_closed(tmp_path):
    app = _app(tmp_path, critical=("client_guard",))
    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is False
    assert "msguard" in verdict["unprotected"]
    assert "updater" in verdict["unprotected"]
    assert "does not protect" in integrity.describe(verdict)


def test_untouched_shipped_build_passes(tmp_path):
    app = _app(tmp_path)
    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is True
    assert verdict["checked"] == EXPECTED_CHECKED
    assert verdict["mismatches"] == []
    assert f"integrity ok ({EXPECTED_CHECKED} files)" in integrity.describe(verdict)


def test_a_manifest_that_declares_units_but_omits_their_files_fails_closed(tmp_path):
    """Listing the units in ``critical`` is not enough: they must be hashed."""
    app = _app(tmp_path)
    manifest = integrity.load_manifest(str(app))
    assert manifest is not None
    manifest["files"] = {}
    integrity.write_manifest(str(app), manifest)

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is False
    assert set(verdict["unprotected"]) == set(integrity.REQUIRED_CRITICAL)


def test_a_bare_critical_prefix_protects_the_compiled_unit(tmp_path):
    """``critical: [client_guard]`` must mark the .pyd, not just a path match."""
    app = _app(tmp_path)          # critical = REQUIRED_CRITICAL (bare names)
    (app / "units" / "client_guard.pyd").write_text("tampered\n", encoding="utf-8")

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is False
    assert verdict["critical"] == ["units/client_guard.pyd"]


def test_full_path_critical_entries_are_honoured(tmp_path):
    """The release pipeline's real form: ``critical`` lists the exact files."""
    app = _app(tmp_path, critical=UNIT_FILES)

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is True
    assert not verdict.get("unprotected")


def test_changed_ui_asset_is_a_warning_not_a_failure(tmp_path):
    app = _app(tmp_path)
    (app / "ui" / "app.js").write_text("patched\n", encoding="utf-8")

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is True
    assert verdict["mismatches"] == ["ui/app.js"]
    assert verdict["critical"] == []
    assert "changed after the build" in integrity.describe(verdict)


def test_changed_guard_module_stops_the_start(tmp_path):
    app = _app(tmp_path, critical=("client_guard",))
    (app / "client_guard" / "verifier.py").write_text("X = 2\n", encoding="utf-8")

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is False
    assert verdict["critical"] == ["client_guard/verifier.py"]


def test_a_deleted_critical_module_stops_the_start(tmp_path):
    app = _app(tmp_path)
    (app / "client_guard" / "verifier.py").unlink()

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is False
    assert verdict["critical"] == ["client_guard/verifier.py (missing)"]
    assert "changed after the build" in integrity.describe(verdict)


def test_skip_integrity_environment_escape(tmp_path, monkeypatch):
    """The escape works for a SOURCE run and is ignored by a shipped build.

    Layer 4: ``ORDERCART_SKIP_INTEGRITY`` must never disarm a frozen build -
    an environment variable cannot be the only thing standing between a
    tampered install and the licence gate.
    """
    app = _app(tmp_path, critical=("client_guard",))
    (app / "client_guard" / "verifier.py").write_text("X = 2\n", encoding="utf-8")
    monkeypatch.setenv(integrity.SKIP_INTEGRITY_ENV, "1")

    # Source run: the switch is honoured (the developer is the debugger).
    verdict = integrity.preflight(str(app), frozen=False)
    assert verdict["ok"] is True
    assert verdict["skipped"]

    # Shipped build: the switch is ignored and the tamper is caught.
    verdict = integrity.preflight(str(app), frozen=True)
    assert verdict["ok"] is False
    assert not verdict["skipped"]


def test_a_debugger_stops_a_shipped_build(tmp_path, monkeypatch):
    app = _app(tmp_path)
    monkeypatch.setattr(integrity, "debugger_present", lambda: True)

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is False
    assert verdict["debugger"] is True
    assert "debugger is attached" in integrity.describe(verdict)


def test_the_debugger_escape_is_honoured(tmp_path, monkeypatch):
    app = _app(tmp_path)
    monkeypatch.setattr(integrity, "debugger_present", lambda: True)
    monkeypatch.setenv(integrity.ALLOW_DEBUGGER_ENV, "1")

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is True
    assert verdict["debugger"] is True


def test_manifest_json_is_readable_and_sorted(tmp_path):
    app = _app(tmp_path)
    text = (app / integrity.MANIFEST_NAME).read_text(encoding="utf-8")

    payload = json.loads(text)
    assert payload["app"] == "OrderCart"
    assert text.endswith("\n")
    assert list(payload["files"]) == sorted(payload["files"])


# ---------------------------------------------------------------------------
# backward-compatible manifest location (2.2.0 -> 2.3.2)
# ---------------------------------------------------------------------------
def test_the_root_manifest_wins_over_the_internal_copy(tmp_path):
    app = _app(tmp_path)
    root = json.loads((app / integrity.MANIFEST_NAME).read_text(encoding="utf-8"))
    other = dict(root, version="tampered")
    internal = app / "_internal"
    internal.mkdir()
    (internal / integrity.MANIFEST_NAME).write_text(
        json.dumps(other), encoding="utf-8"
    )

    assert integrity.manifest_path(str(app)) == integrity.MANIFEST_NAME
    assert integrity.load_manifest(str(app))["version"] == root["version"]


def test_an_internal_manifest_is_used_when_the_root_copy_is_gone(tmp_path):
    app = _app(tmp_path)
    internal = app / "_internal"
    internal.mkdir()
    shutil.move(
        str(app / integrity.MANIFEST_NAME),
        str(internal / integrity.MANIFEST_NAME),
    )
    # Layer 4: the signature moves with the manifest it signs.
    shutil.move(
        str(app / (integrity.MANIFEST_NAME + ".sig")),
        str(internal / (integrity.MANIFEST_NAME + ".sig")),
    )

    assert integrity.manifest_path(str(app)) == integrity.INTERNAL_MANIFEST_NAME
    assert integrity.load_manifest(str(app)) is not None
    verdict = integrity.preflight(str(app), frozen=True)
    assert verdict["ok"] is True
    assert verdict["checked"] == EXPECTED_CHECKED
    assert verdict["manifest_path"] == integrity.INTERNAL_MANIFEST_NAME


def test_paths_in_the_internal_manifest_resolve_against_the_app_root(tmp_path):
    app = _app(tmp_path)
    internal = app / "_internal"
    internal.mkdir()
    shutil.move(
        str(app / integrity.MANIFEST_NAME),
        str(internal / integrity.MANIFEST_NAME),
    )
    shutil.move(
        str(app / (integrity.MANIFEST_NAME + ".sig")),
        str(internal / (integrity.MANIFEST_NAME + ".sig")),
    )

    # A 2.2.0-era upgrade replaces _internal/ but leaves ui/ and the guard in
    # the app root.  The fallback manifest must still hash those root files.
    (app / "ui" / "app.js").write_text("tampered\n", encoding="utf-8")
    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is True           # a picture is a warning only
    assert verdict["mismatches"] == ["ui/app.js"]
    assert verdict["checked"] == EXPECTED_CHECKED


def test_an_unreadable_root_manifest_fails_closed_despite_the_fallback(tmp_path):
    app = _app(tmp_path)
    internal = app / "_internal"
    internal.mkdir()
    shutil.copy2(
        str(app / integrity.MANIFEST_NAME),
        str(internal / integrity.MANIFEST_NAME),
    )
    (app / integrity.MANIFEST_NAME).write_text("{broken", encoding="utf-8")

    verdict = integrity.preflight(str(app), frozen=True)

    assert verdict["ok"] is False
    assert verdict["unreadable_manifest"] is True
    assert verdict.get("missing_manifest") is not True
    assert "could not be read" in integrity.describe(verdict)


def test_a_2_2_0_upgrade_copies_only_exe_and_internal(tmp_path):
    """The exact shape of the old updater: no root manifest afterwards."""
    old = _app(tmp_path)
    (old / "OrderCart.exe").write_bytes(b"old exe")
    upgraded = tmp_path / "upgraded"
    shutil.copytree(str(old), str(upgraded))

    # The new payload carries its manifest inside _internal/ and the 2.2.0
    # updater replaces only these two entries; customer files stay put.
    (upgraded / integrity.MANIFEST_NAME).unlink()
    (upgraded / (integrity.MANIFEST_NAME + ".sig")).unlink()
    (upgraded / "_internal").mkdir(exist_ok=True)
    shutil.copy2(
        str(old / integrity.MANIFEST_NAME),
        str(upgraded / "_internal" / integrity.MANIFEST_NAME),
    )
    shutil.copy2(
        str(old / (integrity.MANIFEST_NAME + ".sig")),
        str(upgraded / "_internal" / (integrity.MANIFEST_NAME + ".sig")),
    )
    (upgraded / "OrderCart.exe").write_bytes(b"new exe")

    verdict = integrity.preflight(str(upgraded), frozen=True)

    assert verdict["ok"] is True
    assert verdict["manifest_path"] == integrity.INTERNAL_MANIFEST_NAME
    assert verdict["checked"] == EXPECTED_CHECKED
    assert "integrity ok" in integrity.describe(verdict)

    # Changing a signed security unit in that upgraded copy still stops the
    # start - the fallback is a location change, not a weaker check.
    (upgraded / "client_guard" / "verifier.py").write_text("X = 2\n", encoding="utf-8")
    broken = integrity.preflight(str(upgraded), frozen=True)
    assert broken["ok"] is False
    assert broken["critical"] == ["client_guard/verifier.py"]
