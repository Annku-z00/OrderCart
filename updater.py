"""
updater.py
==========

Two update channels for OrderCart:

* **GitHub Releases** (the shipped portable build) — :data:`APP_VERSION` is the
  single source of truth for the installed version.  :func:`check_release_update`
  asks the public, binary-only ``Annku-z00/OrderCart-Updates`` repository for
  its latest release, :func:`stage_update` downloads the portable ZIP plus its
  ``SHA256SUMS.txt``, verifies the hash *before* touching the install and
  extracts the payload into ``_update_tmp/``.  :func:`write_apply_script` +
  :func:`launch_apply_script` then hand the replacement to a detached
  PowerShell script that waits for the app to exit, swaps the binaries while
  preserving every customer-data folder, and relaunches the app.

* **Commit check / git pull** (the developer "run from source" case) — the
  legacy :func:`check_for_update` / :func:`apply_update` API compares the
  ``build_info.json`` commit with GitHub and can ``git pull --ff-only`` a
  checkout.  It is kept for source runs and for the old tests.

No token is embedded anywhere: the release repository is public and the
customer copy only ever carries public metadata.  Every network / git problem
is reported as ``{"ok": False, "error": ...}``; nothing here raises into the
GUI.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import urllib.parse
import tempfile
import urllib.request
import zipfile
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

#: Module logger.  ``wait_for_apply_script`` reports a failed handshake marker
#: through it; the app configures the root handler, so no handler is added here.
logger = logging.getLogger("ordercart")

# ---------------------------------------------------------------------------
# Release channel (the shipped portable build)
# ---------------------------------------------------------------------------
#: The installed product version.  This is the one value a release build reads:
#: ``VERSION`` mirrors it, and both ``tools/build_portable.py`` and the test
#: suite refuse a build where the two disagree.
APP_VERSION = "2.3.7"

#: Public, binary-only releases repository.  The source repository
#: (``Annku-z00/OrderCart``) stays private; a customer copy carries no token.
UPDATE_REPO = "Annku-z00/OrderCart-Updates"

#: GitHub asks for a descriptive UA (and rejects some requests without one).
UPDATE_USER_AGENT = "OrderCart-Updater"

#: Release API + assets.  Only HTTPS, only GitHub hosts are ever contacted.
_RELEASE_API = "https://api.github.com/repos/{repo}/releases/latest"
#: Release assets the built-in updater accepts.  The original pipeline named
#: its archive ``OrderCart_Portable_v<version>.zip``; the release pipeline in
#: ``build_pipeline/`` names it ``OrderCart_v<version>_Win64.zip``.  Both are
#: the same ``--onedir`` payload, and :func:`extract_portable_zip` unwraps
#: whichever single root folder the archive carries.
_ASSET_ZIP_PREFIX = "OrderCart_Portable_v"
_ASSET_ZIP_PREFIXES = (_ASSET_ZIP_PREFIX, "OrderCart_v")
_SHA256SUMS_NAME = "SHA256SUMS.txt"
_UPDATE_TMP_NAME = "_update_tmp"
#: New staging lives under the OS temp folder, never inside AppDir: a
#: Program Files install is read-only for a normal user, and a huge ZIP inside
#: the app folder is exactly what a locked/rolled-back update used to leave.
UPDATE_TEMP_PARENT = "OrderCart_update"
#: 20 seconds to let the old process release its DLLs, 500 ms between retries.
LOCK_WAIT_SECONDS = 20
LOCK_RETRY_MS = 500
_LOCK_RETRIES = 20
_UPDATE_TIMEOUT = 5
_DOWNLOAD_TIMEOUT = 60
_MAX_API_BYTES = 2 * 1024 * 1024
#: The extracted payload cap.  The portable app is a few hundred MB at most;
#: 500 MB is far above any real release and far below a zip-bomb.
_MAX_ARCHIVE_BYTES = 500 * 1024 * 1024
#: SHA256SUMS.txt is a couple of lines; anything bigger is not one.
_MAX_SUMS_BYTES = 64 * 1024
#: The signed release manifest produced by the build (Task 1.1).
_RELEASE_MANIFEST_NAME = "release_manifest.json"
_MAX_MANIFEST_BYTES = 16 * 1024
#: The manifest asset name the release pipeline uploads beside the ZIP.
_MANIFEST_ASSET_NAME = "release_manifest.json"
_SIG_ASSET_NAME = "release_manifest.json.sig"

#: Only these hosts may serve a release asset (the API URL redirects to the
#: object hosts on a normal GitHub download).
_ASSET_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)

#: Top-level things the replacement script must never delete or overwrite.
#: The installer keeps all customer state in these folders/files; a botched
#: update that touched them would wipe the seller's history.
PROTECTED_NAMES = (
    "assets",
    "exports",
    "state",
    "review",
    "failed",
    "logs",
    "data",
    "config.yaml",
    "orders.csv",
    _UPDATE_TMP_NAME,
)
PROTECTED_PATTERNS = (
    "*.db",
    "*.db-*",
    "*.sqlite",
    "*.sqlite*",
    "*.lic",
    "*.license",
    "*.pem",
    "*.key",
    "license*.json",
    "licence*.json",
)

#: Top-level release metadata the replacement script must always install.
#: Older updaters copied only ``OrderCart.exe`` and ``_internal\\``, which left
#: a 2.2.0 install without ``asset_manifest.json`` after it updated to 2.3.1.
#: New releases copy these files explicitly, and the runtime also carries a
#: fallback copy inside ``_internal\\``.
METADATA_NAMES = (
    "asset_manifest.json",
    "VERSION",
    "build_info.json",
)

#: Files the portable release ships at its root.  The script removes exactly
#: these (plus whatever the new payload contains) and leaves every other
#: customer file — ``orders.csv``, a custom Notepad list — untouched.
APP_OWNED_NAMES = (
    "OrderCart.exe",
    "_internal",
    "OrderCart.exe.config",
    "app.ico",
    "config.example.yaml",
    "README-PORTABLE.txt",
    # The release pipeline ships these instead of README-PORTABLE.txt.
    "README.txt",
) + METADATA_NAMES

#: ``subprocess`` flags: no console window and detached from this process, so
#: closing OrderCart cannot kill the replacement half-way through.
_DETACHED_FLAGS = 0x00000008 | 0x00000200 if os.name == "nt" else 0

ReleaseFetcher = Callable[[str, int], Dict[str, Any]]
ProgressCallback = Callable[[int, int], None]
AssetDownloader = Callable[[str, str, Optional[ProgressCallback]], None]


class UpdateError(RuntimeError):
    """A release update could not be checked, downloaded or verified."""

#: The public repository the app checks and updates from.
DEFAULT_REPO = "Annku-z00/OrderCart"
DEFAULT_BRANCH = "main"

#: Where the commits list lives (public: 60 requests/hour per IP, no token).
_COMMITS_API = "https://api.github.com/repos/{repo}/commits/{branch}"

#: A short, human-sized commit id.
_SHORT = 7

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")

#: ``subprocess`` flags that keep a console window from flashing on Windows.
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

Runner = Callable[[list, str, int], Tuple[int, str, str]]
Fetcher = Callable[[str, str, int], Dict[str, Any]]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _now() -> str:
    """Local timestamp for ``checked_at`` (ISO-ish, seconds)."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _short(commit: str) -> str:
    return commit[:_SHORT] if commit else ""


def _default_root() -> str:
    """The folder ``VERSION`` / ``build_info.json`` / ``.git`` live in."""
    if getattr(sys, "frozen", False):  # PyInstaller: next to the .exe
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def app_version(root: Optional[str] = None) -> str:
    """The installed version (``VERSION`` file), e.g. ``"1.0.0"``."""
    path = os.path.join(root or _default_root(), "VERSION")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = fh.read().strip()
    except Exception:
        value = ""
    return value or "0.0.0"


def _read_build_info(root: str) -> Dict[str, Any]:
    """``build_info.json`` as a dict (empty when missing or malformed)."""
    path = os.path.join(root, "build_info.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _run_git(args: list, cwd: str, timeout: int = 15) -> Tuple[int, str, str]:
    """Run ``git <args>`` and return ``(returncode, stdout, stderr)``.

    Never raises: a missing git, a timeout and a permission problem all become
    a non-zero return code with a readable message.
    """
    try:
        completed = subprocess.run(
            ["git", *[str(arg) for arg in args]],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        return (
            completed.returncode,
            (completed.stdout or "").strip(),
            (completed.stderr or "").strip(),
        )
    except FileNotFoundError:
        return 127, "", "git is not installed"
    except subprocess.TimeoutExpired:
        return 124, "", f"git timed out after {timeout}s"
    except Exception as exc:  # pragma: no cover - defensive
        return 1, "", str(exc)


def _clean_repo(repo: Optional[str]) -> str:
    value = str(repo or DEFAULT_REPO).strip().strip("/")
    if value.endswith(".git"):
        value = value[:-4]
    return value if _REPO_RE.match(value) else DEFAULT_REPO


def _clean_branch(branch: Optional[str]) -> str:
    value = str(branch or DEFAULT_BRANCH).strip()
    if not value or ".." in value or value.startswith("-"):
        return DEFAULT_BRANCH
    return value if _BRANCH_RE.match(value) else DEFAULT_BRANCH


def repo_url(repo: Optional[str] = None) -> str:
    """``https://github.com/<owner>/<name>`` for the given repo."""
    return "https://github.com/" + _clean_repo(repo)


# ---------------------------------------------------------------------------
# Current / latest commit
# ---------------------------------------------------------------------------
def current_commit(
    root: Optional[str] = None, run: Optional[Runner] = None
) -> str:
    """The commit this install came from ("" when it cannot be known).

    A git checkout asks git — that is always the truth, and it keeps a stale
    generated ``build_info.json`` from making a source run look out of date.
    A PyInstaller build has no ``.git``, so it falls back to the stamp.
    """
    root = root or _default_root()
    if os.path.isdir(os.path.join(root, ".git")):
        runner = run or _run_git
        code, out, _err = runner(["rev-parse", "HEAD"], root, 10)
        if code == 0 and out:
            return out
    return str(_read_build_info(root).get("commit") or "").strip()


def is_git_checkout(root: Optional[str] = None) -> bool:
    """True when ``Update now`` can pull into this folder."""
    return os.path.isdir(os.path.join(root or _default_root(), ".git"))


def github_commit(
    repo: str,
    branch: str,
    timeout: int = 8,
    opener: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """The newest commit on ``branch`` as GitHub reports it.

    ``opener`` is injected by the tests; the default is
    ``urllib.request.urlopen``.  Raises on any network/HTTP problem — the
    caller turns that into an ``ok: False`` result.
    """
    url = _COMMITS_API.format(
        repo=_clean_repo(repo),
        branch=urllib.parse.quote(_clean_branch(branch), safe=""),
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "OrderCart/" + app_version(),
            "Accept": "application/vnd.github+json",
        },
    )
    open_url = opener or urllib.request.urlopen
    with open_url(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict) or not payload.get("sha"):
        raise ValueError("GitHub returned no commit")
    return payload


def _commit_message(payload: Dict[str, Any]) -> str:
    commit = payload.get("commit") or {}
    message = str(commit.get("message") or "").strip()
    return message.splitlines()[0] if message else ""


def _commit_date(payload: Dict[str, Any]) -> str:
    commit = payload.get("commit") or {}
    author = commit.get("author") or commit.get("committer") or {}
    return str(author.get("date") or "")


# ---------------------------------------------------------------------------
# Check
# ---------------------------------------------------------------------------
def check_for_update(
    repo: Optional[str] = None,
    branch: Optional[str] = None,
    root: Optional[str] = None,
    timeout: int = 8,
    fetch: Optional[Fetcher] = None,
    run: Optional[Runner] = None,
) -> Dict[str, Any]:
    """Compare the installed commit with the newest one on GitHub.

    Returns a JSON-safe dict.  ``update_available`` is only true when the
    installed commit is known *and* differs — a build without a stamp says so
    instead of claiming an update it cannot verify.
    """
    repo = _clean_repo(repo)
    branch = _clean_branch(branch)
    root = root or _default_root()
    current = current_commit(root, run=run)
    result: Dict[str, Any] = {
        "ok": False,
        "repo": repo,
        "branch": branch,
        "url": repo_url(repo),
        "version": app_version(root),
        "current": current,
        "current_short": _short(current),
        "can_update": is_git_checkout(root),
        "checked_at": _now(),
    }

    try:
        payload = (fetch or github_commit)(repo, branch, timeout)
    except Exception as exc:
        result["error"] = f"cannot reach GitHub ({type(exc).__name__}: {exc})"
        return result

    latest = str(payload.get("sha") or "").strip()
    if not latest:
        result["error"] = "GitHub returned no commit"
        return result

    result.update({
        "ok": True,
        "latest": latest,
        "latest_short": _short(latest),
        "message": _commit_message(payload),
        "published": _commit_date(payload),
        "update_available": bool(current) and current != latest,
    })
    if not current:
        result["note"] = (
            "this build has no commit stamp - rebuild it to enable updates"
        )
    return result


# ---------------------------------------------------------------------------
# Apply (git only)
# ---------------------------------------------------------------------------
def apply_update(
    root: Optional[str] = None,
    branch: Optional[str] = None,
    timeout: int = 300,
    run: Optional[Runner] = None,
) -> Dict[str, Any]:
    """``git pull --ff-only`` the configured branch into ``root``.

    A build that was not cloned from GitHub cannot be updated this way; the
    result then points the seller at the repository instead of half-patching
    the folder.  The caller restarts the app afterwards.
    """
    root = root or _default_root()
    branch = _clean_branch(branch)
    if not is_git_checkout(root):
        return {
            "ok": False,
            "needs_reinstall": True,
            "url": repo_url(),
            "error": (
                "This copy was installed from a build, not cloned with git - "
                "download the newest release from GitHub instead."
            ),
        }

    runner = run or _run_git
    code, out, err = runner(["pull", "--ff-only", "origin", branch], root, timeout)
    combined = "\n".join(part for part in (out, err) if part).strip()
    if code != 0:
        return {
            "ok": False,
            "error": combined or f"git pull failed (exit {code})",
            "output": combined,
        }
    return {
        "ok": True,
        "branch": branch,
        "output": combined,
        "restart": True,
    }


# ---------------------------------------------------------------------------
# SemVer
# ---------------------------------------------------------------------------
_VERSION_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)\.(\d+)"
    r"(?:-([0-9A-Za-z.-]+))?"
    r"(?:\+[0-9A-Za-z.-]+)?$"
)


def normalize_version(value: Any) -> str:
    """``"v1.2.3"`` -> ``"1.2.3"``; ``""`` when the value is not SemVer.

    A release tag is allowed to carry the conventional leading ``v`` and build
    metadata; the number that is compared and displayed is the plain
    ``major.minor.patch[-prerelease]`` form.
    """
    match = _VERSION_RE.match(str(value or "").strip())
    if not match:
        return ""
    version = f"{int(match.group(1))}.{int(match.group(2))}.{int(match.group(3))}"
    if match.group(4):
        version += f"-{match.group(4)}"
    return version


def parse_version(
    value: Any,
) -> Optional[Tuple[int, int, int, str]]:
    """``"v1.2.3-rc.1"`` -> ``(1, 2, 3, "rc.1")``; ``None`` when invalid."""
    normalized = normalize_version(value)
    if not normalized:
        return None
    core, _, prerelease = normalized.partition("-")
    major, minor, patch = (int(part) for part in core.split("."))
    return major, minor, patch, prerelease


def _prerelease_key(value: str) -> tuple:
    """Sort key where a stable release outranks its prereleases."""
    if not value:
        return (1, ())
    parts = []
    for part in value.split("."):
        if part.isdigit():
            parts.append((0, int(part)))
        else:
            parts.append((1, part))
    return (0, tuple(parts))


def version_key(value: Any) -> Optional[tuple]:
    """Comparable SemVer key, or ``None`` for a malformed version."""
    parsed = parse_version(value)
    if parsed is None:
        return None
    major, minor, patch, prerelease = parsed
    return major, minor, patch, _prerelease_key(prerelease)


def is_newer(candidate: Any, current: Any) -> bool:
    """True only when both versions parse and ``candidate > current``."""
    left = version_key(candidate)
    right = version_key(current)
    if left is None or right is None:
        return False
    return left > right


# ---------------------------------------------------------------------------
# Release check (public GitHub Releases API)
# ---------------------------------------------------------------------------
def _clean_update_repo(repo: Optional[str] = None) -> str:
    value = str(repo or UPDATE_REPO).strip().strip("/")
    if value.endswith(".git"):
        value = value[:-4]
    return value if _REPO_RE.match(value) else UPDATE_REPO


def releases_url(repo: Optional[str] = None) -> str:
    """The public releases page — the manual fallback for a built copy."""
    return "https://github.com/" + _clean_update_repo(repo) + "/releases"


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _https_github_url(url: Any, hosts: Iterable[str] = _ASSET_HOSTS) -> bool:
    """True for an HTTPS URL on one of the allowed GitHub hosts."""
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
    except Exception:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in set(hosts)


def github_release(
    repo: str,
    timeout: int = _UPDATE_TIMEOUT,
    opener: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """The latest GitHub release as a dict (raises on network/HTTP errors)."""
    url = _RELEASE_API.format(repo=_clean_update_repo(repo))
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": UPDATE_USER_AGENT,
            "Accept": "application/vnd.github+json",
        },
    )
    open_url = opener or urllib.request.urlopen
    with open_url(request, timeout=timeout) as response:
        body = response.read(_MAX_API_BYTES + 1)
    if len(body) > _MAX_API_BYTES:
        raise ValueError("GitHub release response is too large")
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("GitHub returned no release document")
    return payload


def _release_asset(
    assets: Iterable[Any], *, zip_asset: bool
) -> Optional[Dict[str, Any]]:
    """Pick the portable ZIP (or ``SHA256SUMS.txt``) from a release payload."""
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        if not name or os.path.basename(name) != name:
            continue
        if zip_asset:
            lowered = name.lower()
            if (
                lowered.endswith(".zip")
                and lowered.startswith(
                    tuple(prefix.lower() for prefix in _ASSET_ZIP_PREFIXES)
                )
            ):
                return asset
        elif name == _SHA256SUMS_NAME:
            return asset
    return None


def _release_asset_by_name(assets: Iterable[Any], name: str) -> Optional[Dict[str, Any]]:
    """One release asset by exact file name, or ``None``."""
    for asset in assets:
        if isinstance(asset, dict) and str(asset.get("name") or "") == name:
            return asset
    return None


def check_release_update(
    repo: Optional[str] = None,
    current: Optional[str] = None,
    root: Optional[str] = None,
    timeout: int = _UPDATE_TIMEOUT,
    fetch: Optional[ReleaseFetcher] = None,
) -> Dict[str, Any]:
    """Compare ``APP_VERSION`` with the newest published GitHub release.

    The return value is JSON-safe and always carries ``ok``.  A release whose
    asset is missing, not HTTPS or belongs to a different host stays visible
    (``update_available`` can be true) but is never installable
    (``can_update: False``), so the UI can only offer the releases page.
    """
    repo = _clean_update_repo(repo)
    root = root or _default_root()
    raw_current = current if current is not None else APP_VERSION
    installed = (
        normalize_version(raw_current)
        or normalize_version(APP_VERSION)
        or str(raw_current or "")
    )
    result: Dict[str, Any] = {
        "ok": False,
        "release": True,
        "channel": "release",
        "version": installed,
        "repo": repo,
        "url": releases_url(repo),
        "checked_at": _now_iso(),
    }

    try:
        payload = (fetch or github_release)(repo, timeout)
    except Exception as exc:
        result["error"] = f"cannot reach GitHub ({type(exc).__name__}: {exc})"
        return result

    tag = str(payload.get("tag_name") or "").strip()
    latest = normalize_version(tag)
    if not latest:
        result["error"] = "GitHub returned no SemVer release tag"
        return result

    assets = payload.get("assets") or []
    zip_asset = _release_asset(assets, zip_asset=True)
    sums_asset = _release_asset(assets, zip_asset=False)
    sig_asset = _release_asset_by_name(assets, _SIG_ASSET_NAME)
    sig_url = str(sig_asset.get("browser_download_url") or "") if sig_asset else ""
    if not _https_github_url(sig_url):
        sig_url = ""
    manifest_asset = _release_asset_by_name(assets, _RELEASE_MANIFEST_NAME)
    manifest_url = (
        str(manifest_asset.get("browser_download_url") or "")
        if manifest_asset else ""
    )
    if not _https_github_url(manifest_url):
        manifest_url = ""
    try:
        archive_size = int(zip_asset.get("size") or 0) if zip_asset else 0
    except (TypeError, ValueError):
        archive_size = 0
    result.update(
        {
            "ok": True,
            "latest": latest,
            "tag": tag,
            "notes": str(payload.get("body") or "").strip(),
            "published": str(payload.get("published_at") or ""),
            "release_url": str(payload.get("html_url") or releases_url(repo)),
            "update_available": is_newer(latest, installed),
            "size": archive_size,
            "asset_name": str(zip_asset.get("name") or "") if zip_asset else "",
            "asset_url": str(zip_asset.get("browser_download_url") or "")
            if zip_asset
            else "",
            "sha_asset_name": _SHA256SUMS_NAME if sums_asset else "",
            "sha_url": str(sums_asset.get("browser_download_url") or "")
            if sums_asset
            else "",
            "manifest_url": manifest_url,
            "sig_url": sig_url,
        }
    )

    can_update = True
    note = ""
    if is_git_checkout(root):
        can_update = False
        note = (
            "This is a source checkout - use git pull, or download the "
            "portable release from GitHub."
        )
    elif not zip_asset:
        can_update = False
        note = (
            "The release has no OrderCart_v*.zip or "
            "OrderCart_Portable_v*.zip asset."
        )
    elif not sums_asset:
        can_update = False
        note = "The release has no SHA256SUMS.txt - the download cannot be verified."
    elif not (sig_url and manifest_url):
        # A release without a detached signature can no longer be installed:
        # SHA-256 alone proves integrity, not authenticity (Critical #2).
        can_update = False
        note = (
            "The release has no release_manifest.json / .sig - this build "
            "only installs RSA-signed releases."
        )
    elif not _https_github_url(result["asset_url"]):
        can_update = False
        note = "The release asset is not served over HTTPS by GitHub."
    elif not _https_github_url(result["sha_url"]):
        can_update = False
        note = "The checksum file is not served over HTTPS by GitHub."

    result["can_update"] = can_update
    if note:
        result["note"] = note
    return result


# ---------------------------------------------------------------------------
# Download + SHA-256 verification
# ---------------------------------------------------------------------------
def sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def parse_sha256sums(text: str) -> Dict[str, str]:
    """Parse ``<sha256>  <filename>`` lines (the ``sha256sum`` format)."""
    table: Dict[str, str] = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts
        if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            continue
        name = os.path.basename(name.strip().lstrip("*"))
        if name:
            table[name] = digest.lower()
    return table


def verify_download(path: str, sums_text: str, filename: str) -> str:
    """Verify ``path`` against ``filename`` in ``SHA256SUMS.txt``.

    Raises :class:`UpdateError` on a missing entry or a mismatch; the caller
    deletes the staging folder before reporting the failure.
    """
    expected = parse_sha256sums(sums_text).get(os.path.basename(filename))
    if not expected:
        raise UpdateError(f"{_SHA256SUMS_NAME} has no entry for {filename}")
    actual = sha256_file(path)
    if not hmac.compare_digest(actual, expected):
        raise UpdateError(
            f"SHA-256 mismatch for {filename} "
            f"(expected {expected}, got {actual})"
        )
    return actual


# ---------------------------------------------------------------------------
# RSA release-manifest verification (Task 1.2 — Critical #2)
# ---------------------------------------------------------------------------
#: The seller's RSA-2048 **public** key, the same one ``client_guard.pubkey``
#: embeds for the licence ledger (``tools/generate_msguard_keys.py`` writes
#: both).  Loaded through ``msguard.rsa`` (PKCS#1 v1.5 + SHA-256), so a release
#: manifest that does not carry this key's signature is never trusted — the
#: SHA-256 sum from GitHub proves the download did not corrupt, never who made
#: it.  The ``msguard`` unit ships inside the exe (``REQUIRED_CRITICAL``), so
#: this import has no runtime dependency.
from msguard import rsa as _rsa  # noqa: E402

try:
    from client_guard import pubkey as _pubkey  # noqa: E402
except ImportError:  # a source run outside the package root: updates stay off
    _pubkey = None  # type: ignore[assignment]


def _manifest_message(manifest: Dict[str, Any]) -> bytes:
    """The exact bytes the signature commits to.

    Only the five manifest fields, in a fixed order, joined with newlines:
    a manifest that changes anything (version, tag, asset name, hash, size)
    invalidates the signature.
    """
    parts = [
        "ordercart-release-manifest-v1",
        str(manifest.get("version") or ""),
        str(manifest.get("tag") or ""),
        str(manifest.get("asset_name") or ""),
        str(manifest.get("sha256") or ""),
        str(manifest.get("size") or ""),
    ]
    return ("\n".join(parts)).encode("utf-8")


def verify_signed_release(
    release: Dict[str, Any],
    zip_path: str,
    sums_path: str,
    update_dir: str,
    *,
    downloader: Optional[AssetDownloader] = None,
    timeout: int = _DOWNLOAD_TIMEOUT,
    opener: Optional[Callable[..., Any]] = None,
) -> None:
    """Verify the release is authentic **before** the payload is trusted.

    Order of trust, all enforced here:

    1. download ``release_manifest.json`` + ``.sig`` from the release (the
       build signs the manifest with the seller's offline RSA key);
    2. the manifest must verify against ``client_guard.pubkey``'s embedded
       key — an attacker serving their own manifest+sum pair cannot sign it;
    3. the manifest must name this exact asset, version, tag, SHA-256 and
       size, matching both the release metadata and the downloaded file;
    4. the SHA-256 sum from ``SHA256SUMS.txt`` must then agree with the
       manifest — a mismatch means the release was re-tagged or tampered.

    Raises :class:`UpdateError` on anything unsigned, mismatched or malformed.
    """
    key = _pubkey.public_key()
    if key is None:
        raise UpdateError("no RSA public key is embedded - updates are disabled")

    def default_download(
        url: str, destination: str, callback: Optional[ProgressCallback]
    ) -> None:
        download_file(
            url, destination, timeout=timeout, opener=opener,
            max_bytes=_MAX_MANIFEST_BYTES,
        )

    download = downloader or default_download
    manifest_path = os.path.join(update_dir, _RELEASE_MANIFEST_NAME)
    sig_path = os.path.join(update_dir, _SIG_ASSET_NAME)

    manifest_url = str(release.get("manifest_url") or "")
    sig_url = str(release.get("sig_url") or "")
    if not manifest_url or not sig_url:
        raise UpdateError(
            "the release has no signed manifest - this build only installs "
            "RSA-signed releases"
        )

    download(manifest_url, manifest_path, None)
    download(sig_url, sig_path, None)

    try:
        with open(manifest_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(_MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise UpdateError(f"the release manifest cannot be read ({exc})") from exc
    if len(text) > _MAX_MANIFEST_BYTES:
        raise UpdateError("the release manifest is too large")
    try:
        manifest = json.loads(text)
    except ValueError as exc:
        raise UpdateError("the release manifest is not valid JSON") from exc
    if not isinstance(manifest, dict):
        raise UpdateError("the release manifest is not an object")

    try:
        with open(sig_path, "r", encoding="utf-8", errors="replace") as fh:
            sig_b64 = fh.read(_MAX_MANIFEST_BYTES + 1).strip()
    except OSError as exc:
        raise UpdateError(f"the manifest signature cannot be read ({exc})") from exc
    if not sig_b64 or len(sig_b64) > 1024:
        raise UpdateError("the release manifest signature is malformed")

    if not _rsa.verify_b64(key, _manifest_message(manifest), sig_b64):
        raise UpdateError(
            "the release manifest signature does not verify - refusing an "
            "unsigned or tampered update"
        )

    # The manifest must describe THIS release, not a better one the attacker
    # also served.  Every field is compared against what we already know.
    if str(manifest.get("asset_name") or "") != os.path.basename(
        str(release.get("asset_name") or "")
    ):
        raise UpdateError("the signed manifest names a different asset")
    if str(manifest.get("tag") or "") != str(release.get("tag") or ""):
        raise UpdateError("the signed manifest names a different tag")
    manifest_version = normalize_version(manifest.get("version"))
    release_version = normalize_version(release.get("latest"))
    if not manifest_version or manifest_version != release_version:
        raise UpdateError("the signed manifest names a different version")

    # The SHA-256 in the manifest must be the real file's, and SHA256SUMS.txt
    # must carry the same value: two independent statements, one file.
    actual = sha256_file(zip_path)
    if not hmac.compare_digest(actual, str(manifest.get("sha256") or "")):
        raise UpdateError("the signed SHA-256 does not match the downloaded ZIP")
    try:
        with open(sums_path, "r", encoding="utf-8", errors="replace") as fh:
            sums_text = fh.read(_MAX_SUMS_BYTES)
    except OSError as exc:
        raise UpdateError(f"SHA256SUMS.txt cannot be read ({exc})") from exc
    if len(sums_text) > _MAX_SUMS_BYTES:
        raise UpdateError("SHA256SUMS.txt is too large")
    expected_sums = parse_sha256sums(sums_text).get(
        os.path.basename(str(release.get("asset_name") or ""))
    )
    if not expected_sums or not hmac.compare_digest(actual, expected_sums):
        raise UpdateError("SHA256SUMS.txt disagrees with the signed manifest")
    try:
        declared_size = int(manifest.get("size") or 0)
    except (TypeError, ValueError):
        declared_size = 0
    if declared_size and declared_size != os.path.getsize(zip_path):
        raise UpdateError("the signed size does not match the downloaded ZIP")


# Module-level install lock (Task 1.4): the manual Install button and the
# auto-install worker share ONE apply path, so two PowerShell swap scripts can
# never run against the same AppDir.  ``_release_update_worker`` takes it for
# the whole apply; ``_auto_install_worker`` refuses while it is held.
_INSTALL_LOCK = threading.RLock()


def _tag_lock_path(update_dir: str) -> str:
    """The per-tag lock file next to the staging folder."""
    return update_dir.rstrip("\\/") + ".lock"


def _acquire_tag_lock(update_dir: str) -> Optional[str]:
    """Exclusive lock on a staging folder; ``None`` when another process holds it.

    The file holds this process' PID and is created atomically (``O_EXCL``).
    ``cleanup_stale_update`` refuses to delete a folder whose lock names a
    living process, so a second instance can never delete a live download's
    staging folder mid-stream.
    """
    path = _tag_lock_path(update_dir)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    except OSError as exc:
        raise UpdateError(f"cannot lock the staging folder ({exc})") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except OSError:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return path


def _release_tag_lock_held(update_dir: str) -> bool:
    """True while another *live* process holds the staging folder's lock."""
    path = _tag_lock_path(update_dir)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            pid = int(fh.read().strip() or "0")
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        # A PID that is running (tasklist knows it) keeps the folder alive.
        try:
            completed = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=10,
                creationflags=_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return "No tasks" not in (completed.stdout or "")
    try:  # pragma: no cover - Windows-first codebase
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _release_tag_lock_release(update_dir: str) -> None:
    try:
        os.remove(_tag_lock_path(update_dir))
    except OSError:
        pass


def download_file(
    url: str,
    destination: str,
    timeout: int = _DOWNLOAD_TIMEOUT,
    progress: Optional[ProgressCallback] = None,
    opener: Optional[Callable[..., Any]] = None,
    max_bytes: int = _MAX_ARCHIVE_BYTES,
) -> str:
    """Download ``url`` to ``destination`` with a size cap and progress ticks."""
    if not _https_github_url(url):
        raise UpdateError(f"refusing a non-GitHub download URL: {url}")
    request = urllib.request.Request(
        url, headers={"User-Agent": UPDATE_USER_AGENT}
    )
    open_url = opener or urllib.request.urlopen
    temporary = destination + ".part"
    try:
        with open_url(request, timeout=timeout) as response:
            final_url = getattr(response, "geturl", lambda: url)()
            if not _https_github_url(final_url):
                raise UpdateError(
                    f"download redirected to an untrusted host: {final_url}"
                )
            headers = getattr(response, "headers", None)
            try:
                total = int(headers.get("Content-Length") or 0) if headers else 0
            except (TypeError, ValueError):
                total = 0
            if total > max_bytes:
                raise UpdateError("the update archive is too large")
            received = 0
            with open(temporary, "wb") as fh:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > max_bytes:
                        raise UpdateError("the update archive is too large")
                    fh.write(chunk)
                    if progress is not None:
                        progress(received, total)
        os.replace(temporary, destination)
    except Exception:
        try:
            if os.path.exists(temporary):
                os.remove(temporary)
        except OSError:
            pass
        raise
    return destination


# ---------------------------------------------------------------------------
# Safe ZIP extraction
# ---------------------------------------------------------------------------
def _normalized_zip_name(name: str) -> str:
    """Return a safe relative ``a/b/c`` zip path, or raise ``UpdateError``."""
    raw = str(name or "").replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise UpdateError(f"unsafe path in update archive: {name!r}")
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise UpdateError(f"unsafe path in update archive: {name!r}")
    return "/".join(parts)


def extract_portable_zip(zip_path: str, destination: str) -> str:
    """Extract a portable release and unwrap its single ``OrderCart_Portable/`` root.

    Returns the folder that holds ``OrderCart.exe`` and ``_internal/`` — the
    exact payload the replacement script copies into the app folder.  Every
    entry is validated first: absolute paths, drive letters, ``..`` and symlink
    entries are rejected before a single byte is written.
    """
    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise UpdateError(f"the update archive is not a valid ZIP ({exc})") from exc

    with archive:
        infos = archive.infolist()
        if not infos:
            raise UpdateError("the update archive is empty")
        names = []
        for info in infos:
            names.append(_normalized_zip_name(info.filename))
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise UpdateError("the update archive contains a symbolic link")

        file_names = [
            name for info, name in zip(infos, names) if not info.is_dir()
        ]
        roots = {name.split("/", 1)[0] for name in file_names}
        if len(roots) != 1:
            raise UpdateError(
                "the update archive must contain one OrderCart_Portable folder"
            )
        root = roots.pop()
        if any(
            name != root and not name.startswith(root + "/")
            for name in file_names
        ):
            raise UpdateError("the update archive has files outside its root folder")

        # The size cap is enforced on bytes ACTUALLY WRITTEN, never on the
        # central-directory sizes a crafted ZIP can under-report (a ZIP64
        # entry may declare 1 KB while the stream writes gigabytes).
        written = 0
        os.makedirs(destination, exist_ok=True)
        for info, name in zip(infos, names):
            if info.is_dir():
                os.makedirs(
                    os.path.join(destination, *name.split("/")), exist_ok=True
                )
                continue
            target = os.path.join(destination, *name.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(info) as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(256 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > _MAX_ARCHIVE_BYTES:
                        raise UpdateError(
                            "the extracted update is too large"
                        )
                    dst.write(chunk)

    payload = os.path.join(destination, root)
    if not os.path.isfile(os.path.join(payload, "OrderCart.exe")):
        raise UpdateError("the update archive has no OrderCart.exe")
    if not os.path.isdir(os.path.join(payload, "_internal")):
        raise UpdateError("the update archive has no _internal folder")
    return payload


# ---------------------------------------------------------------------------
# Detached Windows replacement
# ---------------------------------------------------------------------------
_POWERSHELL_TEMPLATE = r"""# OrderCart self-updater - generated by updater.py.  Do not edit.
param(
    [Parameter(Mandatory=$true)][int]$ProcessId,
    [Parameter(Mandatory=$true)][string]$AppDir,
    [Parameter(Mandatory=$true)][string]$SourceDir,
    [Parameter(Mandatory=$true)][string]$ExeName,
    [switch]$SkipWait,
    [switch]$NoRelaunch
)

$ErrorActionPreference = 'Stop'
$UpdateDir = $PSScriptRoot
if (-not $UpdateDir) { $UpdateDir = Split-Path -Parent $MyInvocation.MyCommand.Path }
$LogDir = Join-Path $AppDir 'logs'
try {
    New-Item -ItemType Directory -Force -Path $LogDir -ErrorAction Stop | Out-Null
} catch {
    # A read-only Program Files folder cannot hold the log either.
    $LogDir = Join-Path $env:TEMP 'OrderCart_update_logs'
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
}
$LogPath = Join-Path $LogDir 'update.log'

function Write-UpdateLog([string]$Message) {
    try {
        $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $Message
        Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
    } catch { }
}

# A short lock on the exe or a DLL must never become a silent rollback.
function Invoke-WithRetry([scriptblock]$Action, [string]$What) {
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        try {
            & $Action
            return $true
        } catch {
            if ($attempt -eq 19) { Write-UpdateLog "ERROR $What - $($_.Exception.Message)" }
            Start-Sleep -Milliseconds 500
        }
    }
    return $false
}

$ProtectedNames = @(@PROTECTED_NAMES@)
$ProtectedPatterns = @(@PROTECTED_PATTERNS@)
$AppOwnedNames = @(@APP_OWNED_NAMES@)
$ReleaseMetadata = @(@RELEASE_METADATA@)

function Test-IsProtected([string]$Name) {
    if ($ProtectedNames -contains $Name) { return $true }
    foreach ($pattern in $ProtectedPatterns) {
        if ($Name -like $pattern) { return $true }
    }
    return $false
}

Write-UpdateLog "update starting (pid=$ProcessId, source=$SourceDir)"
# Task 3.4 (relaunch): an elevated PowerShell must never relaunch the app as
# administrator - the relaunched process would then own every file it writes
# (state DBs, WAL, logs) and a later standard-user run can fail on them.
# explorer.exe starts the exe in the interactive user's session, un-elevated.
function Start-AppRelaunch {
    $exe = Join-Path $AppDir $ExeName
    if (-not (Test-Path -LiteralPath $exe)) { return }
    try {
        Start-Process -FilePath 'explorer.exe' -ArgumentList "`"$exe`"" -ErrorAction Stop
        return
    } catch { }
    Start-Process -FilePath $exe -WorkingDirectory $AppDir
}
# Both archive layouts ship: a flat payload and a single root folder.  Find
# the folder that actually holds the exe and its _internal dependencies.
$PayloadDir = $SourceDir
if (-not (Test-Path -LiteralPath (Join-Path $PayloadDir $ExeName))) {
    $candidate = Get-ChildItem -LiteralPath $SourceDir -Recurse -File -Filter $ExeName -ErrorAction SilentlyContinue |
        Where-Object { Test-Path -LiteralPath (Join-Path $_.DirectoryName '_internal') } |
        Select-Object -First 1
    if ($candidate) { $PayloadDir = $candidate.DirectoryName }
    Write-UpdateLog "detected payload folder: $PayloadDir"
}

# Handshake with the app: the payload checks below can still fail (antivirus
# quarantine, a cleanup deleting the staging folder, a corrupt ZIP).  The app
# writes ``update_started.ok`` and waits for the script's own log before it
# releases its locks and exits, so a bail-out never costs the seller a
# vanished app with no update applied.  Every failure line is written to that
# log (next to the script) AND the shared update.log.
#
# Task 3.4: both marker files carry a line of ``<base64-HMAC> <payload>``
# signed with a per-staging key the app generated in-process.  The app only
# trusts a "payload ok" line whose MAC it can reproduce; a local attacker
# forging ``apply_update.log`` or ``update_started.ok`` in %TEMP% no longer
# kills the app, and only this script (which the app wrote) can pass.
$StartedMarker = Join-Path $UpdateDir 'update_started.ok'
$ScriptLog = Join-Path $UpdateDir 'apply_update.log'
$SharedSecret = '@SHARED_SECRET@'

function Get-Mac([string]$Message) {
    $hmac = New-Object System.Security.Cryptography.HMACSHA256
    $hmac.Key = [System.Text.Encoding]::UTF8.GetBytes($SharedSecret)
    $hash = $hmac.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($Message))
    return [Convert]::ToBase64String($hash)
}

function Test-SignedLine([string]$Path, [string]$Prefix) {
    # Returns the payload of the first line "<Prefix> <mac> <payload>" whose
    # MAC matches; $null when no correctly signed line exists.
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    try {
        foreach ($line in @(Get-Content -LiteralPath $Path -ErrorAction Stop)) {
            if (-not $line.StartsWith($Prefix + ' ')) { continue }
            $rest = $line.Substring($Prefix.Length + 1)
            $space = $rest.IndexOf(' ')
            if ($space -lt 0) { continue }
            $mac = $rest.Substring(0, $space)
            $payload = $rest.Substring($space + 1)
            $expected = Get-Mac ($Prefix + ' ' + $payload)
            if ($mac -ceq $expected) { return $payload }
        }
    } catch { }
    return $null
}

function Write-ScriptLog([string]$Message) {
    try {
        $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $Message
        $mac = Get-Mac $Message
        Add-Content -LiteralPath $ScriptLog -Value "$mac $line" -Encoding UTF8
    } catch { }
}

function Wait-ForStart {
    if ($SkipWait) { return $true }
    $deadline = (Get-Date).AddSeconds(25)
    while ((Get-Date) -lt $deadline) {
        if (Test-Path -LiteralPath $StartedMarker) {
            $payload = Test-SignedLine $StartedMarker 'START'
            if ($payload -eq '1') { return $true }
        }
        Start-Sleep -Milliseconds 250
    }
    return $false
}

if (-not (Wait-ForStart)) {
    Write-ScriptLog "ERROR the app never signalled - update cancelled before the swap"
    Write-UpdateLog "ERROR the app never signalled - update cancelled before the swap"
    exit 1
}
if (-not (Test-Path -LiteralPath (Join-Path $PayloadDir $ExeName))) {
    Write-ScriptLog "ERROR the staged payload has no $ExeName"
    Write-UpdateLog "ERROR the staged payload has no $ExeName"
    exit 1
}
if (-not (Test-Path -LiteralPath (Join-Path $PayloadDir '_internal'))) {
    Write-ScriptLog "ERROR the staged payload has no _internal folder"
    Write-UpdateLog "ERROR the staged payload has no _internal folder"
    exit 1
}
Write-ScriptLog "payload ok - swapping binaries"

if (-not $SkipWait) {
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 500
    }
    if (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue) {
        Write-UpdateLog "ERROR the old process is still running - nothing was changed"
        exit 1
    }
    Start-Sleep -Milliseconds 500
}

$BackupDir = Join-Path $UpdateDir 'backup'
if (Test-Path -LiteralPath $BackupDir) { Remove-Item -LiteralPath $BackupDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
$Moved = @()
try {
    foreach ($item in @(Get-ChildItem -LiteralPath $AppDir -Force)) {
        if ($item.FullName -eq $UpdateDir) { continue }
        if (Test-IsProtected $item.Name) {
            Write-UpdateLog "keep customer data: $($item.Name)"
            continue
        }
        if (($AppOwnedNames -contains $item.Name) -or ($item.FullName -eq (Join-Path $AppDir $ExeName))) {
            if (-not (Invoke-WithRetry { Move-Item -LiteralPath $item.FullName -Destination (Join-Path $BackupDir $item.Name) -Force -ErrorAction Stop } "move $($item.Name)")) {
                throw "could not move $($item.Name)"
            }
            $Moved += $item.Name
        }
    }
    foreach ($item in @(Get-ChildItem -LiteralPath $PayloadDir -Force)) {
        if (Test-IsProtected $item.Name) {
            Write-UpdateLog "skip protected payload entry: $($item.Name)"
            continue
        }
        if (-not (Invoke-WithRetry { Copy-Item -LiteralPath $item.FullName -Destination (Join-Path $AppDir $item.Name) -Recurse -Force -ErrorAction Stop } "copy $($item.Name)")) {
            throw "could not copy $($item.Name)"
        }
    }
    # Be explicit about release metadata: the integrity manifest and version
    # files must land at the app root even if a future payload filter changes.
    foreach ($name in $ReleaseMetadata) {
        $sourceFile = Join-Path $PayloadDir $name
        if (Test-Path -LiteralPath $sourceFile) {
            if (-not (Invoke-WithRetry { Copy-Item -LiteralPath $sourceFile -Destination (Join-Path $AppDir $name) -Force -ErrorAction Stop } "copy $name")) {
                throw "could not copy $name"
            }
        }
    }
    Write-UpdateLog "binaries replaced ($($Moved.Count) app entries)"
} catch {
    Write-UpdateLog "ERROR $($_.Exception.Message) - rolling back"
    # Roll back safely.  Two kinds of items can sit in AppDir here:
    #   * OLD files that are already safe in $BackupDir (the move phase got
    #     past them before it failed) - these must be removed so the restore
    #     from backup lands cleanly;
    #   * NEW payload files copied in before the failure - removing these is
    #   also safe, because the restore loop below puts the backup back.
    # What must NEVER be deleted is an app-owned item that is still the ONLY
    # copy: an old entry whose move failed halfway (locked directory, second
    # instance, antivirus).  Those stay in AppDir and are overwritten by the
    # backup copy with -Force, never removed first.
    foreach ($item in @(Get-ChildItem -LiteralPath $AppDir -Force)) {
        if ($item.FullName -eq $UpdateDir) { continue }
        if (Test-IsProtected $item.Name) { continue }
        $isAppOwned = (($AppOwnedNames -contains $item.Name) -or
                       ($item.FullName -eq (Join-Path $AppDir $ExeName)))
        if (-not $isAppOwned) { continue }
        $safeInBackup = Test-Path -LiteralPath (Join-Path $BackupDir $item.Name)
        $isNewPayload = Test-Path -LiteralPath (Join-Path $PayloadDir $item.Name)
        # An old entry with no backup copy is the only copy: leave it alone.
        if ((-not $safeInBackup) -and (-not $isNewPayload)) {
            Write-UpdateLog "keep (only copy, not backed up): $($item.Name)"
            continue
        }
        try { Remove-Item -LiteralPath $item.FullName -Recurse -Force -ErrorAction Stop } catch { }
    }
    foreach ($item in @(Get-ChildItem -LiteralPath $BackupDir -Force)) {
        try { Move-Item -LiteralPath $item.FullName -Destination (Join-Path $AppDir $item.Name) -Force -ErrorAction Stop } catch { }
    }
    if ((-not $NoRelaunch) -and (Test-Path -LiteralPath (Join-Path $AppDir $ExeName))) {
        Start-AppRelaunch
    }
    exit 1
}

if (-not $NoRelaunch) {
    Start-AppRelaunch
}
Write-UpdateLog "update complete"

# The staging folder lives outside AppDir (under %TEMP%).  Removing the
# script's own folder removes the ZIP, payload and rollback backup together.
# A file handle can linger for a moment, hence the bounded retry loop.
Start-Sleep -Milliseconds 300
for ($attempt = 0; $attempt -lt 20; $attempt++) {
    try {
        Remove-Item -LiteralPath $UpdateDir -Recurse -Force -ErrorAction Stop
        break
    } catch {
        Start-Sleep -Milliseconds 500
    }
}
exit 0
"""


def _ps_array(values: Iterable[str]) -> str:
    return ", ".join("'" + str(value).replace("'", "''") + "'" for value in values)


def apply_script_text(shared_secret: str = "") -> str:
    """The PowerShell replacement script with the current whitelist embedded."""
    secret = str(shared_secret or "").replace("'", "''")
    return (
        _POWERSHELL_TEMPLATE.replace("@PROTECTED_NAMES@", _ps_array(PROTECTED_NAMES))
        .replace("@PROTECTED_PATTERNS@", _ps_array(PROTECTED_PATTERNS))
        .replace("@APP_OWNED_NAMES@", _ps_array(APP_OWNED_NAMES))
        .replace("@RELEASE_METADATA@", _ps_array(METADATA_NAMES))
        .replace("@SHARED_SECRET@", secret)
    )


def write_apply_script(update_dir: str, shared_secret: str = "") -> Tuple[str, str]:
    """Write ``<update_dir>/apply_update.ps1``; return ``(path, secret)``.

    The secret is generated per staging folder unless the caller supplies one:
    it HMACs every handshake line so a forged marker/log in ``%TEMP%`` cannot
    fake a successful swap or kill the app (Task 3.4).
    """
    if not shared_secret:
        import secrets as _secrets

        shared_secret = _secrets.token_hex(32)
    os.makedirs(update_dir, exist_ok=True)
    path = os.path.join(update_dir, "apply_update.ps1")
    with open(path, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write(apply_script_text(shared_secret))
    return path, shared_secret


def powershell_path() -> str:
    """Absolute path to Windows PowerShell 5.1 (never a PATH lookup)."""
    root = (
        os.environ.get("SystemRoot")
        or os.environ.get("WINDIR")
        or r"C:\Windows"
    )
    return os.path.join(
        root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _default_elevator(powershell: str, arguments: str, app_dir: str) -> Any:
    """Ask for UAC consent synchronously and return only on approval.

    ``ShellExecuteW(..., 'runas', ...)`` blocks until the consent dialog is
    answered, so a decline is a real exception the caller can handle *before*
    it stops auto-reply or kills the app.  Return values <= 32 are Win32
    errors (1223 = the user clicked No).
    """
    if os.name != "nt":  # pragma: no cover - Windows-only path
        raise UpdateError("UAC elevation is only available on Windows")
    import ctypes

    result = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", powershell, arguments, app_dir, 0
    )
    if int(result) <= 32:
        raise UpdateError(
            f"UAC elevation was declined or unavailable (code {int(result)})"
        )
    return result


def launch_apply_script(
    script_path: str,
    process_id: int,
    app_dir: str,
    source_dir: str,
    exe_name: str = "OrderCart.exe",
    elevate: bool = False,
    elevator: Optional[Callable[[str, str, str], Any]] = None,
) -> Optional[subprocess.Popen]:
    """Start the replacement script detached, hidden and outside our console.

    ``elevate=True`` synchronously requests UAC consent for an AppDir a normal
    user cannot write (typically ``C:\\Program Files``).  A returned value
    means the seller approved; a raise means nothing was stopped or changed.
    """
    powershell = powershell_path()
    if not os.path.isfile(powershell):
        raise UpdateError("Windows PowerShell was not found")
    command = [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
        "-ProcessId",
        str(int(process_id)),
        "-AppDir",
        str(app_dir),
        "-SourceDir",
        str(source_dir),
        "-ExeName",
        str(exe_name),
    ]
    if elevate:
        # The elevated process is spawned by the shell, never from our PID, so
        # the script's "wait for the old process to exit" still works.  The
        # consent dialog is awaited here: a decline raises before any lock is
        # released or the app is terminated.
        arguments = subprocess.list2cmdline(command[1:])
        (elevator or _default_elevator)(powershell, arguments, str(app_dir))
        return None
    return subprocess.Popen(
        command,
        close_fds=True,
        creationflags=_DETACHED_FLAGS,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def terminate_process() -> None:
    """Hard-exit the app so Windows releases the exe and every ``_internal`` DLL.

    Kept as a tiny module-level function so a unit test can replace it instead
    of monkeypatching ``os._exit`` (which would end the pytest process).
    """
    os._exit(0)


#: Name of the handshake marker the replacement script looks for before it
#: touches any file (``update_started.ok`` inside the staging folder).
UPDATE_STARTED_MARKER = "update_started.ok"


def _hmac_line(secret: str, prefix: str, payload: str) -> str:
    """``<prefix> <base64-HMAC> <payload>`` — the signed handshake line."""
    mac = hmac.new(
        secret.encode("utf-8"),
        f"{prefix} {payload}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return f"{prefix} {base64.b64encode(mac).decode('ascii')} {payload}"


def _script_log_mac(secret: str, line: str) -> str:
    """The MAC the PowerShell script puts in front of each log line."""
    return base64.b64encode(
        hmac.new(secret.encode("utf-8"), line.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")


def _read_signed_lines(path: str, prefix: str, secret: str) -> List[str]:
    """Payloads of every correctly MACed ``<prefix> ...`` line in ``path``."""
    payloads: List[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(1024 * 1024)
    except OSError:
        return payloads
    for line in text.splitlines():
        if not line.startswith(prefix + " "):
            continue
        rest = line[len(prefix) + 1:]
        mac, _, payload = rest.partition(" ")
        if not payload or not mac:
            continue
        expected = hmac.new(
            secret.encode("utf-8"),
            f"{prefix} {payload}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
        try:
            given = base64.b64decode(mac, validate=True)
        except Exception:
            continue
        if hmac.compare_digest(given, expected):
            payloads.append(payload)
    return payloads


def _read_script_log(secret: str, path: str) -> List[str]:
    """The lines of ``apply_update.log`` whose leading MAC verifies.

    The script writes ``<base64-HMAC> <timestamp> <message>``; unsigned or
    tampered lines (a local attacker forging the log in %TEMP%) never appear.
    """
    lines: List[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(1024 * 1024)
    except OSError:
        return lines
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        mac, _, message = raw.partition(" ")
        if not message:
            continue
        expected = _script_log_mac(secret, message)
        if mac == expected:
            lines.append(message)
    return lines


def wait_for_apply_script(
    update_dir: str, timeout: float = 20.0, interval: float = 0.25,
    shared_secret: str = "",
) -> bool:
    """Signal the apply script to proceed, then wait for its readiness.

    The PowerShell script validates the staged payload (exe + ``_internal``)
    and can still fail on it: an antivirus quarantine, a cleanup deleting the
    folder, a corrupt extraction.  The app must not release its locks and
    ``os._exit`` before it knows the script got past those checks, or the
    seller just sees the app vanish with no update applied.

    Sequence: write the ``update_started.ok`` marker (the script waits up to
    25 s for it), then poll for the script's *exit*: the marker folder is
    removed on success and the script logs an ERROR line on every failure
    path.  Returns ``True`` only when the swap demonstrably started; a
    timeout or a dead script means the caller must stay alive and report the
    failure instead of exiting.
    """
    import time as _time

    marker = os.path.join(str(update_dir), UPDATE_STARTED_MARKER)
    secret = str(shared_secret or "")
    try:
        with open(marker, "w", encoding="utf-8") as fh:
            # Task 3.4: the marker is MACed, so a forged ``update_started.ok``
            # in %TEMP% no longer lets the app exit on a fake handshake.
            fh.write(_hmac_line(secret, "START", "1") + "\n")
    except OSError as exc:
        logger.warning("event=update_handshake_write_failed error=%s", exc)
        return False
    # The script logs every failure line into ``apply_update.log`` next to the
    # marker and writes "payload ok - swapping binaries" once it is through
    # the checks.  Wait for either a correctly MACed "payload ok" line
    # (success: the swap started and the app may exit) or a signed ERROR line
    # / the timeout (the caller must stay alive and report the failure
    # instead of exiting).  Unsigned lines are ignored: a local attacker who
    # can write this folder cannot fake either signal.
    script_log = os.path.join(str(update_dir), "apply_update.log")
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        for message in _read_script_log(secret, script_log):
            if "ERROR" in message:
                return False
            if "payload ok" in message:
                return True
        _time.sleep(interval)
    return False


# ---------------------------------------------------------------------------
# Staging (download -> verify -> extract -> script)
# ---------------------------------------------------------------------------
def _remove_tree(path: str) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def app_dir_writable(root: Optional[str] = None) -> bool:
    """True when a normal user can create and replace files in AppDir."""
    directory = root or _default_root()
    try:
        with tempfile.TemporaryFile(dir=directory):
            return True
    except OSError:
        return False


def update_staging_dir(release: Dict[str, Any], root: Optional[str] = None) -> str:
    """The per-tag staging folder under ``%TEMP%\\OrderCart_update``.

    Keeping it outside AppDir is what makes a read-only Program Files install
    updatable without the customer copying files by hand.
    """
    tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(release.get("latest") or "release"))
    return os.path.join(
        tempfile.gettempdir(), UPDATE_TEMP_PARENT, (tag or "release")[:64]
    )


def cleanup_stale_update(
    root: Optional[str] = None, max_age_seconds: int = 3600
) -> bool:
    """Delete abandoned staging folders older than ``max_age_seconds``.

    Runs at app start so a crash during a download cannot leave a gigabyte of
    ZIP behind.  Both the legacy in-app ``_update_tmp`` and the current
    ``%TEMP%\\OrderCart_update\\<tag>`` folders are cleaned.  The age guard means
    a *running* replacement script (which relaunches the app while it is still
    removing its own folder) is never disturbed.
    """
    import time as _time

    candidates = [os.path.join(root or _default_root(), _UPDATE_TMP_NAME)]
    temp_parent = os.path.join(tempfile.gettempdir(), UPDATE_TEMP_PARENT)
    try:
        candidates.extend(
            os.path.join(temp_parent, name) for name in os.listdir(temp_parent)
        )
    except OSError:
        pass
    removed = False
    for path in candidates:
        try:
            if _time.time() - os.path.getmtime(path) < max_age_seconds:
                continue
        except OSError:
            continue
        # A live download's staging folder is never deleted: the per-tag lock
        # file names the process holding it (Task 1.4).
        if _release_tag_lock_held(path):
            continue
        _remove_tree(path)
        if not os.path.exists(path):
            removed = True
    return removed


def stage_update(
    release: Dict[str, Any],
    root: Optional[str] = None,
    *,
    progress: Optional[ProgressCallback] = None,
    downloader: Optional[AssetDownloader] = None,
    timeout: int = _DOWNLOAD_TIMEOUT,
    opener: Optional[Callable[..., Any]] = None,
    staging_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Download, verify and extract a release, ready for the apply script.

    Nothing in the existing install is touched here: the ZIP and checksum are
    written under ``%TEMP%/OrderCart_update/<tag>/`` (or an explicit
    ``staging_dir`` for tests), the hash is checked, and only then is the
    payload extracted into ``<staging>/extracted/``.  A hash mismatch or any
    malformed archive deletes the whole staging folder and returns
    ``{"ok": False, "error": ...}``.
    """
    root = root or _default_root()
    asset_name = os.path.basename(str(release.get("asset_name") or ""))
    asset_url = str(release.get("asset_url") or "")
    sha_url = str(release.get("sha_url") or "")
    if not asset_name.lower().endswith(".zip"):
        return {"ok": False, "error": "the release has no portable ZIP asset"}
    if not asset_url or not sha_url:
        return {"ok": False, "error": "the release has no checksum asset"}

    update_dir = staging_dir or update_staging_dir(release, root)
    # Per-tag lock (Task 1.4): a second instance (or a restarted app) must
    # never delete or reuse the staging folder another live download is using.
    tag_lock = _acquire_tag_lock(update_dir)
    if tag_lock is None:
        return {
            "ok": False,
            "error": "another update is already staging this release - try again later",
        }
    _remove_tree(update_dir)
    os.makedirs(update_dir, exist_ok=True)
    zip_path = os.path.join(update_dir, asset_name)
    sums_path = os.path.join(update_dir, _SHA256SUMS_NAME)
    extracted = os.path.join(update_dir, "extracted")

    def default_download(
        url: str, destination: str, callback: Optional[ProgressCallback]
    ) -> None:
        download_file(
            url,
            destination,
            timeout=timeout,
            progress=callback,
            opener=opener,
        )

    download = downloader or default_download
    actual = ""
    try:
        download(asset_url, zip_path, progress)
        download(sha_url, sums_path, None)
        with open(sums_path, "r", encoding="utf-8", errors="replace") as fh:
            sums_text = fh.read(_MAX_SUMS_BYTES)
        actual = verify_download(zip_path, sums_text, asset_name)
        # Authenticity BEFORE trust (Task 1.2): the release pipeline has
        # already placed the RSA-signed manifest + .sig beside the archive in
        # the staging folder.  The manifest must verify against the embedded
        # seller key, and the SHA-256/size in it must match this exact file,
        # before any byte of the archive is extracted.
        verify_signed_release(
            release, zip_path, sums_path, update_dir,
            downloader=downloader, timeout=timeout, opener=opener,
        )
        payload = extract_portable_zip(zip_path, extracted)
        script_path, shared_secret = write_apply_script(update_dir)
    except UpdateError as exc:
        _remove_tree(update_dir)
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a network/zip error is a result
        _remove_tree(update_dir)
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        _release_tag_lock_release(update_dir)

    return {
        "ok": True,
        "version": str(release.get("latest") or ""),
        "update_dir": update_dir,
        "zip": zip_path,
        "payload": payload,
        "script": script_path,
        "sha256": actual,
        "size": os.path.getsize(zip_path),
        # The per-staging handshake key (Task 3.4): the caller must pass it
        # to wait_for_apply_script so a forged marker in %TEMP% is ignored.
        "shared_secret": shared_secret,
    }
