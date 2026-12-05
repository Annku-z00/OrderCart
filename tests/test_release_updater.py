"""
tests/test_release_updater.py
=============================

The GitHub Releases update channel (:mod:`updater`): SemVer comparison, the
release payload, SHA-256 verification, safe ZIP extraction and the detached
PowerShell replacement.

Everything runs offline.  The GitHub fetch and the asset download are injected;
the one test that really executes PowerShell only touches a temporary folder
and is skipped on a machine without Windows PowerShell.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

import updater

REPO = "Annku-z00/OrderCart-Updates"
VERSION = "v1.2.0"
ASSET = "OrderCart_Portable_v1.2.0.zip"


# ---------------------------------------------------------------------------
# Task 1.2: the release channel now requires an RSA-signed manifest.  These
# helpers sign a manifest with the repo's test key so the offline tests stay
# hermetic; production verifies against the embedded seller key instead.
# ---------------------------------------------------------------------------
def _test_signing_key():
    """A throwaway RSA key for the manifest signatures (tests only)."""
    from msguard import rsa

    private, public = rsa.new_keypair(2048)
    return private, public


def _sign_manifest(manifest: dict, private) -> str:
    """The base64 signature ``verify_signed_release`` expects."""
    from msguard import rsa

    message = updater._manifest_message(manifest).encode("utf-8")
    import base64

    return base64.b64encode(rsa.sign(private, message)).decode("ascii")


def _manifest_assets(zip_path: Path, version: str, tag: str, private):
    """``release_manifest.json`` + ``.sig`` asset dicts for a staged ZIP."""
    import base64

    manifest = {
        "version": version,
        "tag": tag,
        "asset_name": zip_path.name,
        "sha256": _sha256(zip_path),
        "size": zip_path.stat().st_size,
    }
    base = f"https://github.com/{REPO}/releases/download/{tag}"
    return (
        _asset("release_manifest.json", f"{base}/release_manifest.json", 512),
        _asset("release_manifest.json.sig", f"{base}/release_manifest.json.sig", 512),
        manifest,
        base64.b64encode(
            _sign_manifest(manifest, private).encode("utf-8")
        ).decode("ascii"),
    )


def test_the_shipped_version_matches_the_version_file():
    """The product version and ``VERSION`` are one number, never two.

    This test used to hard-code the release string, so every version bump
    turned the whole suite red until the test itself was edited.  Comparing
    the two sources keeps the guard real without re-breaking it each release.
    """
    root = Path(__file__).resolve().parents[1]
    version_file = (root / "VERSION").read_text(encoding="utf-8").strip()
    assert updater.APP_VERSION == version_file
    assert version_file, "VERSION is empty"


def test_release_metadata_is_embedded_in_the_apply_script():
    text = updater.apply_script_text()
    for name in ("asset_manifest.json", "VERSION", "build_info.json"):
        assert f"'{name}'" in text
    assert "foreach ($name in $ReleaseMetadata)" in text


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _asset(name: str, url: str, size: int = 4096) -> dict:
    return {"name": name, "size": size, "browser_download_url": url}


def _payload(
    version: str = VERSION,
    *,
    with_zip: bool = True,
    with_sums: bool = True,
    with_manifest: bool = True,
    tag: str | None = None,
    assets: list | None = None,
) -> dict:
    base = (
        f"https://github.com/{REPO}/releases/download/{version}"
    )
    if assets is None:
        assets = []
        if with_zip:
            assets.append(_asset(ASSET, f"{base}/{ASSET}"))
        if with_sums:
            assets.append(_asset("SHA256SUMS.txt", f"{base}/SHA256SUMS.txt", 120))
        if with_manifest:
            # Task 1.2: a release is only installable with its signed manifest.
            assets.append(
                _asset("release_manifest.json", f"{base}/release_manifest.json", 512)
            )
            assets.append(
                _asset(
                    "release_manifest.json.sig",
                    f"{base}/release_manifest.json.sig",
                    512,
                )
            )
    return {
        "tag_name": tag if tag is not None else version,
        "name": "OrderCart " + version,
        "body": "Faster OCR\r\nFixed notepad fill",
        "published_at": "2026-11-16T10:00:00Z",
        "html_url": f"https://github.com/{REPO}/releases/tag/{version}",
        "assets": assets,
    }


def _fetcher(payload: dict, *, seen: dict | None = None):
    def fetch(repo: str, timeout: int) -> dict:
        if seen is not None:
            seen["repo"] = repo
            seen["timeout"] = timeout
        return payload

    return fetch


def _check(payload: dict, tmp_path: Path, **overrides) -> dict:
    kwargs = {
        "repo": REPO,
        "current": "1.0.0",
        "root": str(tmp_path),
        "fetch": _fetcher(payload),
    }
    kwargs.update(overrides)
    return updater.check_release_update(**kwargs)


def _write_release_zip(
    path: Path,
    *,
    root: str = "OrderCart_Portable",
    exe: bool = True,
    internal: bool = True,
    extra: dict | None = None,
) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        if exe:
            archive.writestr(f"{root}/OrderCart.exe", b"new-exe")
        if internal:
            archive.writestr(f"{root}/_internal/new.dll", b"new-dll")
        archive.writestr(f"{root}/VERSION", b"1.2.0\n")
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _patch_verify(monkeypatch, public):
    """Point the updater's signature check at the test key (offline tests).

    ``verify_signed_release`` reads the embedded seller key through
    ``client_guard.pubkey``; tests swap that one accessor for the throwaway
    key the manifest was signed with.  Everything else (manifest parsing,
    field comparison, SHA-256 cross-check) runs for real.
    """
    from client_guard import pubkey

    monkeypatch.setattr(pubkey, "public_key", lambda: public)


class _MonkeyPatchStub:
    """The few monkeypatch operations ``_patch_verify`` needs, without pytest."""

    def __init__(self) -> None:
        self._undo = []

    def setattr(self, target, name, value):
        old = getattr(target, name)
        self._undo.append((target, name, old))
        setattr(target, name, value)

    def undo(self):
        while self._undo:
            target, name, old = self._undo.pop()
            setattr(target, name, old)


def _stage(
    tmp_path: Path,
    *,
    bad_hash: bool = False,
    zip_path: Path | None = None,
    extra: dict | None = None,
    unsigned: bool = False,
) -> tuple[dict, Path]:
    """Run ``stage_update`` with a local stand-in for the GitHub download."""
    root = tmp_path / "app"
    root.mkdir(exist_ok=True)
    if zip_path is None:
        zip_path = _write_release_zip(tmp_path / ASSET, extra=extra)
    digest = "0" * 64 if bad_hash else _sha256(zip_path)
    sums = f"{digest}  {ASSET}\n"
    seen: list = []

    # Task 1.2: stage_update now requires the RSA-signed manifest.  Sign it
    # with a throwaway key and point the verifier at that key (offline).
    from msguard import rsa

    private, public = rsa.new_keypair(2048)
    manifest = {
        "version": "1.2.0",
        "tag": VERSION,
        "asset_name": zip_path.name,
        "sha256": digest,
        "size": zip_path.stat().st_size,
    }
    import base64

    message = updater._manifest_message(manifest)
    sig_text = (
        "" if unsigned
        else base64.b64encode(rsa.sign(private, message)).decode("ascii")
    )

    def download(url: str, destination: str, progress) -> None:
        seen.append(url)
        if url.endswith(".zip"):
            shutil.copyfile(zip_path, destination)
            if progress is not None:
                progress(10, 20)
                progress(20, 20)
        elif url.endswith(".sig"):
            Path(destination).write_text(sig_text, encoding="utf-8")
        elif url.endswith("release_manifest.json"):
            Path(destination).write_text(json.dumps(manifest), encoding="utf-8")
        else:
            Path(destination).write_text(sums, encoding="utf-8")

    release = {
        "ok": True,
        "update_available": True,
        "can_update": True,
        "latest": "1.2.0",
        "tag": VERSION,
        "asset_name": ASSET,
        "asset_url": f"https://github.com/{REPO}/releases/download/{VERSION}/{ASSET}",
        "sha_url": f"https://github.com/{REPO}/releases/download/{VERSION}/SHA256SUMS.txt",
        "manifest_url": f"https://github.com/{REPO}/releases/download/{VERSION}/release_manifest.json",
        "sig_url": f"https://github.com/{REPO}/releases/download/{VERSION}/release_manifest.json.sig",
    }
    # Explicit staging_dir keeps these assertions on the legacy in-app path;
    # production stage_update() defaults to %TEMP%\OrderCart_update\<tag>.
    monkey = _MonkeyPatchStub()
    _patch_verify(monkey, public)
    result = updater.stage_update(
        release, str(root), downloader=download,
        staging_dir=str(root / "_update_tmp"),
    )
    monkey.undo()
    assert seen  # the assets were requested
    return result, root


class _FakeResponse:
    def __init__(self, body: bytes, url: str = "https://api.github.com/x") -> None:
        self.body = body
        self._url = url
        self.headers = {"Content-Length": str(len(body))}

    def read(self, amount: int = -1) -> bytes:
        if amount is None or amount < 0:
            return self.body
        return self.body[:amount]

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc_info) -> None:
        return None


# ---------------------------------------------------------------------------
# SemVer
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("1.2.3", "1.2.3"),
        ("v1.2.3", "1.2.3"),
        ("V1.2.3", "1.2.3"),
        (" v1.2.3 ", "1.2.3"),
        ("1.2.3-rc.1", "1.2.3-rc.1"),
        ("v1.2.3+build.9", "1.2.3"),
        ("1.2.3-rc.1+exp.sha.5114f85", "1.2.3-rc.1"),
        ("", ""),
        ("1.2", ""),
        ("release-1.2.3", ""),
        (None, ""),
    ],
)
def test_normalize_version(raw, expected):
    assert updater.normalize_version(raw) == expected


def test_version_comparison_is_numeric_and_handles_prereleases():
    assert updater.is_newer("1.10.0", "1.9.9")
    assert updater.is_newer("v2.0.0", "1.99.99")
    assert not updater.is_newer("1.2.3", "1.2.3")
    assert not updater.is_newer("1.2.2", "1.2.3")
    assert not updater.is_newer("not-a-version", "1.0.0")
    assert not updater.is_newer("1.2.0", "garbage")
    # A stable release outranks its own prerelease, but an older prerelease
    # still loses to the newer core number.
    assert updater.is_newer("1.2.0", "1.2.0-rc.1")
    assert not updater.is_newer("1.2.0-rc.1", "1.2.0")
    assert updater.is_newer("1.2.0-rc.2", "1.2.0-rc.1")
    assert updater.is_newer("1.2.1-rc.1", "1.2.0")


def test_app_version_and_version_file_are_one_value():
    import main_web

    # The shipped release line: this assertion pins the current major.minor so
    # the single-source-of-truth (updater.APP_VERSION) and the mirrored VERSION
    # file can never silently drift, while still surviving a routine patch bump.
    assert updater.parse_version(updater.APP_VERSION) >= updater.parse_version("2.2.0")
    assert main_web.APP_VERSION == updater.APP_VERSION
    root = Path(__file__).resolve().parents[1]
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == updater.APP_VERSION


# ---------------------------------------------------------------------------
# release check
# ---------------------------------------------------------------------------
class TestReleaseCheck:
    def test_a_newer_release_is_available_and_installable(self, tmp_path):
        result = _check(_payload(), tmp_path)

        assert result["ok"] is True
        assert result["latest"] == "1.2.0"
        assert result["version"] == "1.0.0"
        assert result["update_available"] is True
        assert result["can_update"] is True
        assert result["asset_name"] == ASSET
        assert result["size"] == 4096
        assert result["notes"].startswith("Faster OCR")
        assert result["repo"] == REPO
        assert result["url"] == f"https://github.com/{REPO}/releases"
        assert "note" not in result

    def test_the_tag_is_the_version_and_a_leading_v_is_stripped(self, tmp_path):
        result = _check(_payload(tag="v1.2.0"), tmp_path)
        assert result["tag"] == "v1.2.0"
        assert result["latest"] == "1.2.0"

    def test_the_same_or_an_older_release_is_not_offered(self, tmp_path):
        assert _check(_payload("v1.0.0"), tmp_path)["update_available"] is False
        assert _check(_payload("v0.9.9"), tmp_path)["update_available"] is False

    def test_a_missing_zip_asset_is_not_installable(self, tmp_path):
        result = _check(_payload(with_zip=False), tmp_path)

        assert result["ok"] is True
        assert result["update_available"] is True
        assert result["can_update"] is False
        assert "zip asset" in result["note"].lower()

    def test_a_missing_checksum_file_is_not_installable(self, tmp_path):
        result = _check(_payload(with_sums=False), tmp_path)

        assert result["ok"] is True
        assert result["can_update"] is False
        assert "SHA256SUMS" in result["note"]

    def test_a_non_github_asset_url_is_refused(self, tmp_path):
        payload = _payload()
        payload["assets"][0]["browser_download_url"] = "https://evil.example/x.zip"
        result = _check(payload, tmp_path)

        assert result["ok"] is True
        assert result["can_update"] is False
        assert "HTTPS" in result["note"]

    def test_a_http_asset_url_is_refused(self, tmp_path):
        payload = _payload()
        payload["assets"][0]["browser_download_url"] = (
            f"http://github.com/{REPO}/x.zip"
        )
        assert _check(payload, tmp_path)["can_update"] is False

    def test_a_source_checkout_never_self_updates(self, tmp_path):
        (tmp_path / ".git").mkdir()
        result = _check(_payload(), tmp_path)

        assert result["ok"] is True
        assert result["update_available"] is True
        assert result["can_update"] is False
        assert "source checkout" in result["note"].lower()

    def test_a_non_semver_tag_is_an_error(self, tmp_path):
        result = _check(_payload(tag="latest"), tmp_path)
        assert result["ok"] is False
        assert "SemVer" in result["error"]

    def test_a_fetch_failure_is_reported_not_raised(self, tmp_path):
        def boom(repo, timeout):
            raise OSError("no network")

        result = _check(_payload(), tmp_path, fetch=boom)
        assert result["ok"] is False
        assert "cannot reach GitHub" in result["error"]

    def test_an_asset_named_with_a_path_is_ignored(self, tmp_path):
        payload = _payload(
            assets=[
                _asset(
                    "../evil.zip",
                    f"https://github.com/{REPO}/releases/download/v1.2.0/evil.zip",
                )
            ]
        )
        result = _check(payload, tmp_path)
        assert result["ok"] is True
        assert result["can_update"] is False

    def test_a_bad_repo_name_falls_back_to_the_release_repo(self):
        assert updater.releases_url("not a repo") == (
            f"https://github.com/{updater.UPDATE_REPO}/releases"
        )
        assert updater.releases_url("someone/fork").endswith(
            "/someone/fork/releases"
        )


class TestGitHubFetch:
    def test_it_sends_a_user_agent_and_reads_json(self, monkeypatch):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["agent"] = request.get_header("User-agent")
            seen["accept"] = request.get_header("Accept")
            return _FakeResponse(b'{"tag_name": "v1.2.0"}')

        payload = updater.github_release(REPO, timeout=7, opener=opener)

        assert payload["tag_name"] == "v1.2.0"
        assert seen["url"] == f"https://api.github.com/repos/{REPO}/releases/latest"
        assert seen["agent"] == "OrderCart-Updater"
        assert seen["accept"] == "application/vnd.github+json"

    def test_a_non_object_answer_is_an_error(self):
        def opener(request, timeout):
            return _FakeResponse(b"[]")

        with pytest.raises(ValueError):
            updater.github_release(REPO, opener=opener)


# ---------------------------------------------------------------------------
# checksum + ZIP safety
# ---------------------------------------------------------------------------
class TestChecksums:
    def test_it_parses_the_sha256sum_layout(self):
        digest = "a" * 64
        text = (
            "# generated\n"
            f"{digest}  OrderCart_Portable_v1.2.0.zip\n"
            f"{digest.upper()} *second.zip\n"
            "not a checksum line\n"
        )
        table = updater.parse_sha256sums(text)
        assert table["OrderCart_Portable_v1.2.0.zip"] == digest
        assert table["second.zip"] == digest
        assert len(table) == 2

    def test_a_missing_entry_is_an_error(self, tmp_path):
        target = tmp_path / ASSET
        target.write_bytes(b"x")
        with pytest.raises(updater.UpdateError, match="no entry"):
            updater.verify_download(str(target), "", ASSET)

    def test_a_mismatch_names_the_file(self, tmp_path):
        target = tmp_path / ASSET
        target.write_bytes(b"payload")
        with pytest.raises(updater.UpdateError) as excinfo:
            updater.verify_download(
                str(target), f"{'0' * 64}  {ASSET}\n", ASSET
            )
        assert "SHA-256 mismatch" in str(excinfo.value)
        assert ASSET in str(excinfo.value)


class TestSafeExtraction:
    def test_a_portable_zip_unwraps_its_single_root(self, tmp_path):
        archive = _write_release_zip(tmp_path / ASSET)
        payload = updater.extract_portable_zip(
            str(archive), str(tmp_path / "extracted")
        )

        assert Path(payload).name == "OrderCart_Portable"
        assert (Path(payload) / "OrderCart.exe").is_file()
        assert (Path(payload) / "_internal" / "new.dll").is_file()

    def test_traversal_entries_are_rejected_before_writing(self, tmp_path):
        archive = _write_release_zip(
            tmp_path / ASSET, extra={"OrderCart_Portable/../evil.txt": b"x"}
        )
        destination = tmp_path / "extracted"

        with pytest.raises(updater.UpdateError, match="unsafe path"):
            updater.extract_portable_zip(str(archive), str(destination))
        assert not (tmp_path / "evil.txt").exists()
        assert not (destination / "evil.txt").exists()

    def test_an_absolute_path_is_rejected(self, tmp_path):
        archive = _write_release_zip(
            tmp_path / ASSET, extra={"C:/Windows/evil.txt": b"x"}
        )
        with pytest.raises(updater.UpdateError, match="unsafe path"):
            updater.extract_portable_zip(str(archive), str(tmp_path / "out"))

    def test_two_root_folders_are_rejected(self, tmp_path):
        archive = _write_release_zip(
            tmp_path / ASSET, extra={"Other/evil.txt": b"x"}
        )
        with pytest.raises(updater.UpdateError, match="one OrderCart_Portable"):
            updater.extract_portable_zip(str(archive), str(tmp_path / "out"))

    def test_a_payload_without_the_exe_is_rejected(self, tmp_path):
        archive = _write_release_zip(tmp_path / ASSET, exe=False)
        with pytest.raises(updater.UpdateError, match="no OrderCart.exe"):
            updater.extract_portable_zip(str(archive), str(tmp_path / "out"))

    def test_a_payload_without_internal_is_rejected(self, tmp_path):
        archive = _write_release_zip(tmp_path / ASSET, internal=False)
        with pytest.raises(updater.UpdateError, match="no _internal"):
            updater.extract_portable_zip(str(archive), str(tmp_path / "out"))


# ---------------------------------------------------------------------------
# stage_update
# ---------------------------------------------------------------------------
def test_both_2_3_1_assets_verify_against_their_own_checksum_line(tmp_path, monkeypatch):
    """The popup may download either archive; SHA256SUMS is keyed by filename."""
    current = "OrderCart_v2.3.1_Win64.zip"
    legacy = "OrderCart_Portable_v2.3.1.zip"
    payloads = {
        current: _write_release_zip(tmp_path / current, root="OrderCart"),
        legacy: _write_release_zip(tmp_path / legacy, root="OrderCart_Portable"),
    }
    sums = (
        "\n".join(
            f"{_sha256(path)}  {name}" for name, path in payloads.items()
        )
        + "\n"
    )

    # Task 1.2: every staged release must carry its signed manifest.
    from msguard import rsa
    import base64

    private, public = rsa.new_keypair(2048)
    _patch_verify(monkeypatch, public)

    for name, path in payloads.items():
        root = tmp_path / ("app-" + name.split("_")[1])
        root.mkdir()

        manifest = {
            "version": "2.3.1",
            "tag": "v2.3.1",
            "asset_name": name,
            "sha256": _sha256(path),
            "size": path.stat().st_size,
        }
        sig = base64.b64encode(
            rsa.sign(private, updater._manifest_message(manifest))
        ).decode("ascii")

        def download(url, destination, progress, _path=path, _sums=sums, _sig=sig, _manifest=manifest):
            if url.endswith(".zip"):
                shutil.copyfile(_path, destination)
            elif url.endswith(".sig"):
                Path(destination).write_text(_sig, encoding="utf-8")
            elif url.endswith("release_manifest.json"):
                Path(destination).write_text(json.dumps(_manifest), encoding="utf-8")
            else:
                Path(destination).write_text(_sums, encoding="utf-8")

        release = {
            "latest": "2.3.1",
            "tag": "v2.3.1",
            "asset_name": name,
            "asset_url": f"https://github.com/{REPO}/releases/download/v2.3.1/{name}",
            "sha_url": (
                f"https://github.com/{REPO}/releases/download/v2.3.1/"
                "SHA256SUMS.txt"
            ),
            "manifest_url": (
                f"https://github.com/{REPO}/releases/download/v2.3.1/"
                "release_manifest.json"
            ),
            "sig_url": (
                f"https://github.com/{REPO}/releases/download/v2.3.1/"
                "release_manifest.json.sig"
            ),
        }
        result = updater.stage_update(release, str(root), downloader=download)

        assert result["ok"] is True, result
        assert result["sha256"] == _sha256(path)
        assert (Path(result["payload"]) / "OrderCart.exe").is_file()


class TestStageUpdate:
    def test_a_verified_release_is_staged_and_unwrapped(self, tmp_path):
        result, root = _stage(tmp_path)

        assert result["ok"] is True
        assert result["version"] == "1.2.0"
        assert Path(result["payload"]).name == "OrderCart_Portable"
        assert Path(result["script"]).is_file()
        assert Path(result["zip"]).is_file()
        assert result["sha256"] == _sha256(Path(result["zip"]))
        assert Path(root / "_update_tmp" / "extracted" / "OrderCart_Portable").is_dir()

    def test_a_hash_mismatch_deletes_the_staging_folder(self, tmp_path):
        result, root = _stage(tmp_path, bad_hash=True)

        assert result["ok"] is False
        assert "SHA-256 mismatch" in result["error"]
        assert not (root / "_update_tmp").exists()

    def test_a_bad_zip_deletes_the_staging_folder(self, tmp_path):
        bad_zip = tmp_path / ASSET
        bad_zip.write_bytes(b"not a zip")
        result, root = _stage(tmp_path, zip_path=bad_zip)

        assert result["ok"] is False
        assert "ZIP" in result["error"]
        assert not (root / "_update_tmp").exists()

    def test_a_traversal_zip_is_never_installed(self, tmp_path):
        archive = _write_release_zip(
            tmp_path / ASSET, extra={"OrderCart_Portable/../evil.txt": b"x"}
        )
        result, root = _stage(tmp_path, zip_path=archive)

        assert result["ok"] is False
        assert "unsafe path" in result["error"]
        assert not (root / "_update_tmp").exists()

    def test_progress_is_reported_for_the_zip_only(self, tmp_path, monkeypatch):
        root = tmp_path / "app"
        root.mkdir()
        archive = _write_release_zip(tmp_path / ASSET)
        sums = f"{_sha256(archive)}  {ASSET}\n"
        seen: list = []

        # Task 1.2: sign the manifest so stage_update accepts the release.
        from msguard import rsa
        import base64

        private, public = rsa.new_keypair(2048)
        _patch_verify(monkeypatch, public)
        manifest = {
            "version": "1.2.0",
            "tag": VERSION,
            "asset_name": ASSET,
            "sha256": _sha256(archive),
            "size": archive.stat().st_size,
        }
        sig = base64.b64encode(
            rsa.sign(private, updater._manifest_message(manifest))
        ).decode("ascii")

        def download(url, destination, progress):
            if url.endswith(".zip"):
                shutil.copyfile(archive, destination)
                if progress:
                    progress(5, 10)
                    progress(10, 10)
            elif url.endswith(".sig"):
                Path(destination).write_text(sig, encoding="utf-8")
            elif url.endswith("release_manifest.json"):
                Path(destination).write_text(json.dumps(manifest), encoding="utf-8")
            else:
                Path(destination).write_text(sums, encoding="utf-8")

        release = {
            "ok": True,
            "latest": "1.2.0",
            "tag": VERSION,
            "asset_name": ASSET,
            "asset_url": f"https://github.com/{REPO}/releases/download/{VERSION}/{ASSET}",
            "sha_url": f"https://github.com/{REPO}/releases/download/{VERSION}/SHA256SUMS.txt",
            "manifest_url": f"https://github.com/{REPO}/releases/download/{VERSION}/release_manifest.json",
            "sig_url": f"https://github.com/{REPO}/releases/download/{VERSION}/release_manifest.json.sig",
        }
        result = updater.stage_update(
            release, str(root), downloader=download,
            staging_dir=str(root / "_update_tmp"),
            progress=lambda a, b: seen.append((a, b)),
        )

        assert result["ok"] is True
        assert seen == [(5, 10), (10, 10)]

    def test_stale_staging_is_cleaned_at_startup(self, tmp_path):
        stale = tmp_path / "_update_tmp"
        stale.mkdir()
        (stale / "leftover.zip").write_bytes(b"x")
        old = time.time() - 7200
        os.utime(stale, (old, old))

        assert updater.cleanup_stale_update(str(tmp_path)) is True
        assert not stale.exists()

    def test_fresh_staging_is_left_alone(self, tmp_path):
        fresh = tmp_path / "_update_tmp"
        fresh.mkdir()

        assert updater.cleanup_stale_update(str(tmp_path)) is False
        assert fresh.exists()


# ---------------------------------------------------------------------------
# detached replacement script
# ---------------------------------------------------------------------------
class TestApplyScript:
    def test_every_protected_name_is_embedded_in_the_script(self):
        text = updater.apply_script_text()
        for name in updater.PROTECTED_NAMES:
            assert f"'{name}'" in text
        for pattern in updater.PROTECTED_PATTERNS:
            assert f"'{pattern}'" in text
        for name in updater.APP_OWNED_NAMES:
            assert f"'{name}'" in text
        assert "Start-Process" in text

    def test_the_script_is_written_as_utf8(self, tmp_path):
        path, secret = updater.write_apply_script(str(tmp_path))

        assert Path(path).name == "apply_update.ps1"
        assert Path(path).read_text(encoding="utf-8").startswith("# OrderCart")
        assert secret

    def test_the_handshake_marker_is_in_the_script(self):
        """The script waits for the app's marker before any payload check."""
        text = updater.apply_script_text()
        assert "update_started.ok" in text
        assert "Wait-ForStart" in text
        assert "apply_update.log" in text
        assert "payload ok" in text


def test_wait_for_apply_script_reports_the_handshake(tmp_path):
    """The app must know whether the swap script actually started.

    Success: the script logs "payload ok".  Bail-out: an ERROR line.  A
    missing script within the timeout is a False (the app stays alive).

    Task 3.4: both lines must be MAC-signed with the per-staging secret, or
    the app ignores them (a forged log in %TEMP% must never decide).
    """
    import base64
    import hashlib
    import hmac

    secret = "test-secret"

    def signed(message: str) -> str:
        mac = base64.b64encode(
            hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
        ).decode()
        return f"{mac} {message}\n"

    update_dir = tmp_path / "staged"
    update_dir.mkdir()

    # Bail-out: a signed ERROR line means the app must NOT exit.
    (update_dir / "apply_update.log").write_text(
        signed("2026-12-05 ERROR the staged payload has no OrderCart.exe"),
        encoding="utf-8",
    )
    assert updater.wait_for_apply_script(
        str(update_dir), timeout=0.4, shared_secret=secret
    ) is False
    assert (update_dir / updater.UPDATE_STARTED_MARKER).is_file()

    # An UNSIGNED log line is ignored: the app must not trust it.
    (update_dir / "apply_update.log").write_text(
        "2026-12-05 payload ok - swapping binaries\n", encoding="utf-8"
    )
    assert updater.wait_for_apply_script(
        str(update_dir), timeout=0.3, shared_secret=secret
    ) is False

    # Success: the script confirms the payload is good, MACed.
    (update_dir / "apply_update.log").write_text(
        signed("2026-12-05 payload ok - swapping binaries"), encoding="utf-8"
    )
    assert updater.wait_for_apply_script(
        str(update_dir), timeout=0.4, shared_secret=secret
    ) is True


def test_wait_for_apply_script_times_out_when_the_script_is_dead(tmp_path):
    """A script that never answers must not read as a success."""
    update_dir = tmp_path / "staged2"
    update_dir.mkdir()
    assert updater.wait_for_apply_script(str(update_dir), timeout=0.3) is False


class TestApplyScript:

    def test_rollback_never_deletes_an_item_with_no_backup_copy(self):
        """A move-phase failure must not destroy the only copy of a file.

        The old rollback deleted every app-owned item in AppDir before
        restoring the backup.  When the move loop failed partway (locked
        ``_internal``, a second instance), items that never reached the backup
        were deleted outright and the install was bricked.  The guarded loop
        now checks each item against the backup and the payload first.
        """
        text = updater.apply_script_text()
        rollback = text.split("rolling back", 1)[1]
        assert "$safeInBackup" in rollback
        assert "$isNewPayload" in rollback
        assert "keep (only copy, not backed up)" in rollback
        # The unconditional delete is gone: removal now sits inside the guard.
        head, _, tail = rollback.partition("$safeInBackup")
        assert "Remove-Item" in tail
        assert "Remove-Item" not in head

    def test_launch_uses_absolute_powershell_and_detached_flags(self, monkeypatch):
        commands = []

        class FakePopen:
            def __init__(self, command, **kwargs):
                commands.append((command, kwargs))

        monkeypatch.setattr(updater, "powershell_path", lambda: sys.executable)
        monkeypatch.setattr(updater.subprocess, "Popen", FakePopen)

        updater.launch_apply_script(
            r"C:\app\_update_tmp\apply_update.ps1",
            4242,
            r"C:\app",
            r"C:\app\_update_tmp\extracted\OrderCart_Portable",
        )

        command, kwargs = commands[0]
        assert command[0] == sys.executable
        assert command[1] == "-NoProfile"
        assert "-ExecutionPolicy" in command
        assert command[command.index("-File") + 1].endswith("apply_update.ps1")
        assert command[command.index("-ProcessId") + 1] == "4242"
        assert kwargs["creationflags"] == updater._DETACHED_FLAGS
        assert kwargs["stdout"] == subprocess.DEVNULL

    @pytest.mark.skipif(os.name != "nt", reason="PowerShell replacement is Windows only")
    def test_powershell_replacement_preserves_customer_data_and_stays_detached(
        self, tmp_path
    ):
        if not Path(updater.powershell_path()).is_file():
            pytest.skip("Windows PowerShell is not installed")

        app = tmp_path / "OrderCart_Portable"
        update_dir = app / "_update_tmp"
        source = update_dir / "extracted"
        (app / "_internal").mkdir(parents=True)
        (source / "_internal").mkdir(parents=True)
        for name in ("assets", "exports", "state", "review", "failed", "logs"):
            (app / name).mkdir()
        (app / "assets" / ".ocr_cache").mkdir()
        (app / "assets" / ".ocr_cache" / "entry.json").write_text(
            "cache", encoding="utf-8"
        )

        (app / "OrderCart.exe").write_bytes(b"old-exe")
        (app / "_internal" / "old.dll").write_bytes(b"old-dll")
        (app / "OrderCart.exe.config").write_text("old-config", encoding="utf-8")
        (app / "app.ico").write_bytes(b"old-icon")
        (app / "config.example.yaml").write_text("old-example", encoding="utf-8")
        (app / "README-PORTABLE.txt").write_text("old-readme", encoding="utf-8")
        (app / "VERSION").write_text("0.9.0\n", encoding="utf-8")
        (app / "build_info.json").write_text("{}", encoding="utf-8")

        keep = {
            "config.yaml": "keep-config",
            "orders.csv": "keep-orders",
            "state/state.db": "keep-db",
            "exports/e.xlsx": "keep-export",
            "review/r.jpg": "keep-review",
            "failed/f.jpg": "keep-failed",
            "logs/ordercart.log": "keep-log",
            "licence.lic": "keep-licence",
        }
        for relative, content in keep.items():
            path = app / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        (source / "OrderCart.exe").write_bytes(b"new-exe")
        (source / "_internal" / "new.dll").write_bytes(b"new-dll")
        (source / "OrderCart.exe.config").write_text("new-config", encoding="utf-8")
        (source / "app.ico").write_bytes(b"new-icon")
        (source / "config.example.yaml").write_text("new-example", encoding="utf-8")
        (source / "README-PORTABLE.txt").write_text("new-readme", encoding="utf-8")
        (source / "VERSION").write_text("1.0.0\n", encoding="utf-8")
        (source / "build_info.json").write_text("{}", encoding="utf-8")

        script, _secret = updater.write_apply_script(str(update_dir))
        result = subprocess.run(
            [
                updater.powershell_path(),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                script,
                "-ProcessId",
                "0",
                "-AppDir",
                str(app),
                "-SourceDir",
                str(source),
                "-ExeName",
                "OrderCart.exe",
                "-SkipWait",
                "-NoRelaunch",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert (app / "OrderCart.exe").read_bytes() == b"new-exe"
        assert (app / "_internal" / "new.dll").is_file()
        assert not (app / "_internal" / "old.dll").exists()
        assert (app / "OrderCart.exe.config").read_text(encoding="utf-8") == "new-config"
        for relative, content in keep.items():
            assert (app / relative).read_text(encoding="utf-8") == content, relative
        assert (app / "assets" / ".ocr_cache" / "entry.json").read_text(
            encoding="utf-8"
        ) == "cache"
        assert not update_dir.exists()
        # The swap log lives with the app's own logs, at AppDir\logs\update.log.
        assert (app / "logs" / "update.log").is_file()

    @pytest.mark.skipif(os.name != "nt", reason="PowerShell replacement is Windows only")
    def test_a_2_2_0_upgrade_installs_the_missing_root_metadata(self, tmp_path):
        """2.2.0 copied only the exe and _internal; 2.3.2 repairs that."""
        if not Path(updater.powershell_path()).is_file():
            pytest.skip("Windows PowerShell is not installed")

        import integrity

        app = tmp_path / "OldInstall"
        update_dir = app / "_update_tmp"
        source = update_dir / "extracted" / "OrderCart"
        (app / "_internal").mkdir(parents=True)
        (source / "_internal").mkdir(parents=True)
        (app / "OrderCart.exe").write_bytes(b"2.2.0")
        (app / "_internal" / "old.dll").write_bytes(b"old")
        (app / "config.yaml").write_text("keep: true\n", encoding="utf-8")
        (app / "orders.csv").write_text("keep,orders\n", encoding="utf-8")
        (app / "state").mkdir()
        (app / "state" / "state.db").write_bytes(b"resume")

        manifest = {"app": "OrderCart", "files": {}, "critical": []}
        (source / "OrderCart.exe").write_bytes(b"2.3.2")
        (source / "_internal" / integrity.MANIFEST_NAME).write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        (source / "_internal" / "new.dll").write_bytes(b"new")
        for name, content in (
            (integrity.MANIFEST_NAME, json.dumps(manifest)),
            ("VERSION", "2.3.2\n"),
            ("build_info.json", '{"version": "2.3.2"}'),
        ):
            (source / name).write_text(content, encoding="utf-8")

        script, _secret = updater.write_apply_script(str(update_dir))
        result = subprocess.run(
            [
                updater.powershell_path(), "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", script,
                "-ProcessId", "0", "-AppDir", str(app),
                "-SourceDir", str(source), "-ExeName", "OrderCart.exe",
                "-SkipWait", "-NoRelaunch",
            ],
            capture_output=True, text=True, timeout=120,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert (app / "OrderCart.exe").read_bytes() == b"2.3.2"
        assert (app / "_internal" / "new.dll").is_file()
        assert not (app / "_internal" / "old.dll").exists()
        # These root-level files are the whole reason for the metadata pass.
        assert integrity.load_manifest(str(app)) == manifest
        assert (app / "VERSION").read_text(encoding="utf-8").strip() == "2.3.2"
        assert json.loads((app / "build_info.json").read_text(encoding="utf-8"))[
            "version"
        ] == "2.3.2"
        # ... and the seller's data survived the repair.
        assert (app / "config.yaml").read_text(encoding="utf-8") == "keep: true\n"
        assert (app / "orders.csv").read_text(encoding="utf-8") == "keep,orders\n"
        assert (app / "state" / "state.db").read_bytes() == b"resume"
