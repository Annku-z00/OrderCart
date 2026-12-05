"""integrity.py
==============

Runtime anti-tamper for a **shipped** OrderCart build.

Two cheap checks run once, before the window is created
(:func:`main_web.main`):

1. **A debugger must not be attached.**  ``sys.gettrace()`` catches the Python
   level (pdb / coverage / an injected tracer), ``IsDebuggerPresent`` and
   ``CheckRemoteDebuggerPresent`` catch a native x64dbg / WinDbg session.  A
   source checkout is never checked - the developer *is* the debugger - and
   ``ORDERCART_ALLOW_DEBUGGER=1`` exists for a support session on a customer PC.
2. **The bundled front end must be the one that was built.**  The pipeline
   writes ``asset_manifest.json`` next to ``OrderCart.exe`` with a SHA-256 for
   every ``ui/`` file (and anything else the build wants to pin).  A file whose
   hash no longer matches was edited after the build - a patched
   ``ui/app.js`` is the usual way around a licence overlay.

The check is deliberately **lenient where a false positive would hurt a paying
customer**: only entries the manifest marks ``critical`` (the licence / guard
modules, when the build ships them as files) abort the start; a changed
picture or stylesheet is logged and the app keeps working, because an
antivirus that rewrites a byte must not brick an order run.  A **missing**
manifest in a shipped build is a hard failure: the release pipeline always
writes one, so its absence means the protection was removed.  For installs
upgraded by an older updater that copied only ``OrderCart.exe`` and
``_internal/``, a manifest inside ``_internal/`` is accepted as a fallback;
its paths are still resolved against the app root.  A source run still skips
the whole check (there is no protected build to verify).

Everything here is stdlib-only and import-cheap: this module is imported by
``main_web`` at module level, and ``tests/test_startup_lazy_imports.py`` pins
that importing the entry point stays light.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

MANIFEST_NAME = "asset_manifest.json"
#: The RSA signature of the manifest's own bytes (``MANIFEST_SIG_NAME``
#: beside it, and inside ``_internal/``).  Written by the build with the
#: seller's offline key; verified before any hash in the manifest is trusted.
MANIFEST_SIG_NAME = "asset_manifest.json.sig"
#: Older installers copied only ``OrderCart.exe`` and ``_internal/``; new
#: releases ship a second manifest there so those installs keep their
#: anti-tamper check after an in-app update.
INTERNAL_MANIFEST_NAME = "_internal/" + MANIFEST_NAME
INTERNAL_SIG_NAME = "_internal/" + MANIFEST_SIG_NAME
MANIFEST_VERSION = 1

#: Security units every shipped manifest must declare as ``critical``.  A
#: manifest that does not pin these was either built by an older pipeline or
#: rewritten by a customer; either way the licence core is unprotected, so a
#: shipped build refuses to start (fail closed).
REQUIRED_CRITICAL = (
    "client_guard",
    "msguard",
    "licence",
    "integrity",
    "updater",
)

#: Environment switches (support / CI only - documented in the build README).
ALLOW_DEBUGGER_ENV = "ORDERCART_ALLOW_DEBUGGER"
SKIP_INTEGRITY_ENV = "ORDERCART_SKIP_INTEGRITY"

#: Never hash files bigger than this: the point is to pin the front end, not to
#: read the whole runtime at every start.
MAX_HASH_BYTES = 8 * 1024 * 1024


# ---------------------------------------------------------------------------
# Debugger detection
# ---------------------------------------------------------------------------
def debugger_present() -> bool:
    """True when a Python or native debugger is attached to this process."""
    try:
        if sys.gettrace() is not None:
            return True
    except Exception:  # pragma: no cover - defensive
        pass
    if os.name != "nt":  # pragma: no cover - the product is Windows-only
        return False
    try:
        import ctypes  # local import: never at module level (startup cost)

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if kernel32.IsDebuggerPresent():
            return True
        present = ctypes.c_int(0)
        handle = kernel32.GetCurrentProcess()
        if kernel32.CheckRemoteDebuggerPresent(handle, ctypes.byref(present)):
            return bool(present.value)
    except Exception:  # pragma: no cover - no windll on a stripped runtime
        pass
    return False


# ---------------------------------------------------------------------------
# Asset manifest
# ---------------------------------------------------------------------------
def sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    """Hex SHA-256 of ``path`` (empty string when it cannot be read)."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(chunk_size), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def collect_files(
    app_dir: str,
    patterns: Iterable[str] = ("ui",),
    *,
    also: Iterable[str] = (),
    max_bytes: int = MAX_HASH_BYTES,
) -> List[str]:
    """Relative paths (``/`` separated) of the files to pin.

    ``patterns`` are folder names relative to ``app_dir`` (``"ui"``); ``also``
    are single files.  Files above ``max_bytes`` are skipped.
    """
    found: List[str] = []
    for name in patterns:
        root = os.path.join(app_dir, name)
        if os.path.isfile(root):
            if os.path.getsize(root) <= max_bytes:
                found.append(name.replace("\\", "/"))
            continue
        if not os.path.isdir(root):
            continue
        for base, _dirs, files in os.walk(root):
            for file_name in files:
                full = os.path.join(base, file_name)
                try:
                    if os.path.getsize(full) > max_bytes:
                        continue
                except OSError:
                    continue
                found.append(
                    os.path.relpath(full, app_dir).replace("\\", "/")
                )
    for name in also:
        full = os.path.join(app_dir, name)
        if os.path.isfile(full):
            found.append(name.replace("\\", "/"))
    return sorted(set(found))


def build_manifest(
    app_dir: str,
    *,
    version: str = "",
    critical: Iterable[str] = (),
    patterns: Iterable[str] = ("ui",),
    also: Iterable[str] = (),
    built: str = "",
    max_bytes: int = MAX_HASH_BYTES,
) -> Dict[str, Any]:
    """Describe every pinned file with its SHA-256 (see :data:`MANIFEST_NAME`)."""
    patterns = list(patterns)
    files = collect_files(app_dir, patterns, also=also, max_bytes=max_bytes)
    return {
        "app": "OrderCart",
        "manifest_version": MANIFEST_VERSION,
        "version": version,
        "built": built,
        "algorithm": "sha256",
        "critical": [str(prefix).replace("\\", "/") for prefix in critical],
        "files": {rel: sha256_file(os.path.join(app_dir, rel)) for rel in files},
    }


def write_manifest(app_dir: str, manifest: Dict[str, Any]) -> str:
    """Write ``asset_manifest.json`` into ``app_dir``; return its path."""
    path = os.path.join(app_dir, MANIFEST_NAME)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return path


def manifest_path(app_dir: str) -> str:
    """Where to read the manifest: app root first, ``_internal/`` as fallback.

    A root file that exists but is unreadable is **not** skipped in favour of
    the fallback: that is exactly what a tampered root manifest looks like.
    """
    for relative in (MANIFEST_NAME, INTERNAL_MANIFEST_NAME):
        path = os.path.join(app_dir, *relative.split("/"))
        if os.path.isfile(path):
            return relative
    return ""


def read_manifest_file(path: str) -> Optional[Dict[str, Any]]:
    """Parse a manifest at an exact path; ``None`` when missing or malformed."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return None
    return data


def load_manifest(app_dir: str) -> Optional[Dict[str, Any]]:
    """The shipped manifest (root or ``_internal/``), or ``None`` if unreadable."""
    relative = manifest_path(app_dir)
    if not relative:
        return None
    return read_manifest_file(os.path.join(app_dir, *relative.split("/")))


# ---------------------------------------------------------------------------
# RSA signature of the manifest (Layer 4 - the hashes prove nothing unless
# the manifest itself is authentic: an attacker who can edit the file can
# also edit the hashes it contains).
# ---------------------------------------------------------------------------
def manifest_signature_path(app_dir: str, relative: str = "") -> str:
    """Where the signature of the manifest at ``relative`` lives."""
    rel = relative or manifest_path(app_dir)
    sig_rel = MANIFEST_SIG_NAME if rel == MANIFEST_NAME else INTERNAL_SIG_NAME
    return os.path.join(app_dir, *sig_rel.split("/"))


def _load_public_key():
    """The embedded seller public key, or ``None`` (never raises)."""
    try:
        from client_guard import pubkey as _pubkey

        return _pubkey.public_key()
    except Exception:  # pragma: no cover - a broken import must not crash
        return None


def verify_manifest_signature(app_dir: str, relative: str = "") -> bool:
    """True when ``<dir>/<relative>`` carries a valid seller signature.

    The signature is over the manifest's **exact bytes on disk**: an edited
    manifest (even one line) invalidates it.  Fails closed: no key, no
    signature file, an unreadable file, or a bad signature all return False.
    """
    rel = relative or manifest_path(app_dir)
    if not rel:
        return False
    key = _load_public_key()
    if key is None:
        return False
    try:
        from msguard import rsa as _rsa

        manifest_file = os.path.join(app_dir, *rel.split("/"))
        with open(manifest_file, "rb") as handle:
            data = handle.read()
        sig_path = manifest_signature_path(app_dir, rel)
        with open(sig_path, "r", encoding="utf-8", errors="replace") as handle:
            signature = handle.read().strip()
    except OSError:
        return False
    if not signature or len(signature) > 1024:
        return False
    try:
        return bool(_rsa.verify_b64(key, data, signature))
    except Exception:  # noqa: BLE001 - a malformed signature is "not valid"
        return False


def spot_check(app_dir: str, rng=None) -> Tuple[bool, bool]:
    """Re-verify one random pinned file.  Returns ``(ok, manifest_present)``.

    Cheap periodic companion to :func:`preflight`: the monitor thread calls
    it between licence checks so a file swapped in while the app runs is
    caught, not just at startup.

    The manifest's own RSA signature is verified FIRST (the same check
    :func:`preflight` makes): without it an attacker who can write files at
    runtime could also write a manifest and matching files, and this probe
    would happily compare their hashes and pass.  A missing or unsigned
    manifest answers ``(False, False)`` and the caller decides what that means
    (a source run has none and is skipped by the caller).
    """
    relative = manifest_path(app_dir)
    if not relative:
        return False, False
    if not verify_manifest_signature(app_dir, relative):
        return False, True
    manifest = load_manifest(app_dir)
    if manifest is None:
        return False, False
    files = manifest.get("files") or {}
    if not files:
        return True, True
    import random as _random

    rel = str(_random.choice(list(files))) if rng is None else str(rng.choice(list(files)))
    actual = sha256_file(os.path.join(app_dir, rel.replace("\\", "/")))
    return bool(actual and actual == str(files[rel])), True


def _normalise_path(value: Any) -> str:
    """A manifest path / prefix in the one form the matchers compare."""
    return str(value or "").replace("\\", "/").strip("/").lower()


def _path_stem(value: Any) -> str:
    """The file stem of a path (``a/b/client_guard.cp312.pyd`` -> ``client_guard``)."""
    return _normalise_path(value).rsplit("/", 1)[-1].split(".")[0]


def _critical_entry_matches(entry: Any, rel: Any) -> bool:
    """True when one ``critical`` entry covers the manifest file ``rel``.

    Entries are full relative paths (the release pipeline's form) or bare
    prefixes (``client_guard``).  Matching is case-insensitive and uses the
    same stem / path rules as :func:`_manifest_covers`, so a bare prefix cannot
    downgrade a changed guard binary to a non-fatal UI mismatch.
    """
    entry = _normalise_path(entry)
    rel = _normalise_path(rel)
    if not entry or not rel:
        return False
    if rel == entry or rel.startswith(entry + "/"):
        return True
    if "/" in entry:
        return False
    # A bare unit name covers the compiled unit itself
    # (``client_guard.cp312-win_amd64.pyd``) and a package directory
    # (``_internal/client_guard/verifier.pyd``).
    return _path_stem(rel) == entry or entry in rel.split("/")[:-1]


def _manifest_covers(manifest: Dict[str, Any], prefix: str) -> bool:
    """True when ``prefix`` is declared critical in ``manifest``.

    Entries are relative paths (``_internal/client_guard.cp312-win_amd64.pyd``)
    or bare prefixes; compare the file stem and the leading path part so both
    layouts count.
    """
    wanted = _normalise_path(prefix)
    if not wanted:
        return False
    for raw in manifest.get("critical") or []:
        entry = _normalise_path(raw)
        if not entry:
            continue
        if (
            _path_stem(entry) == wanted
            or entry == wanted
            or entry.startswith(wanted + "/")
        ):
            return True
        if "/" not in wanted and wanted in entry.split("/")[:-1]:
            return True
    return False


def missing_critical(manifest: Dict[str, Any]) -> List[str]:
    """Security units the manifest does not pin (empty when fully protected).

    A unit must be both **declared** critical and represented by at least one
    entry in ``files``.  A manifest that lists every unit in ``critical`` but
    ships an empty / unrelated ``files`` map would otherwise verify nothing at
    all and still pass :func:`preflight`.
    """
    files = [str(rel) for rel in (manifest.get("files") or {})]
    missing: List[str] = []
    for unit in REQUIRED_CRITICAL:
        if not _manifest_covers(manifest, unit):
            missing.append(unit)
            continue
        if not any(_critical_entry_matches(unit, rel) for rel in files):
            missing.append(unit)
    return missing


def verify_manifest(
    manifest: Dict[str, Any],
    app_dir: str,
) -> Tuple[List[str], List[str], int]:
    """Compare the manifest with the files on disk.

    Returns ``(mismatches, critical_mismatches, checked)``.  A file that was
    removed counts as a mismatch (``missing`` in the caller's log line).
    """
    critical_prefixes = [
        str(prefix).replace("\\", "/")
        for prefix in (manifest.get("critical") or [])
    ]

    def _is_critical(rel: str) -> bool:
        # Same normalised stem / prefix rules as ``missing_critical``: a bare
        # ``client_guard`` must mark the compiled guard unit critical, not just
        # a file whose full relative path happens to match.
        return any(_critical_entry_matches(p, rel) for p in critical_prefixes)

    mismatches: List[str] = []
    critical: List[str] = []
    checked = 0
    for rel, expected in (manifest.get("files") or {}).items():
        rel = str(rel).replace("\\", "/")
        checked += 1
        actual = sha256_file(os.path.join(app_dir, rel))
        if actual and actual == str(expected):
            continue
        # A rebuilt file that is not in the list cannot be compared; treat a
        # *missing* file as a mismatch so a deleted guard module is caught.
        label = rel if actual else f"{rel} (missing)"
        mismatches.append(label)
        if _is_critical(rel):
            critical.append(label)
    return mismatches, critical, checked


# ---------------------------------------------------------------------------
# The one call the entry point makes
# ---------------------------------------------------------------------------
def preflight(
    app_dir: Optional[str] = None,
    *,
    frozen: Optional[bool] = None,
) -> Dict[str, Any]:
    """Run the debugger + asset checks.  Never raises.

    Returns ``{"ok", "debugger", "checked", "mismatches", "critical",
    "manifest_path", "missing_manifest", "unreadable_manifest", "unprotected",
    "skipped"}``.  ``ok`` is False only for a reason that must stop the app: a
    debugger in a shipped build, a missing or unreadable manifest, a manifest
    that does not pin the security units, or a **critical** file that changed.
    """
    try:
        import app_paths

        base = os.path.abspath(app_dir or app_paths.get_app_dir())
        shipped = app_paths.is_frozen() if frozen is None else bool(frozen)
    except Exception:  # pragma: no cover - app_paths is always importable
        base = os.path.abspath(app_dir or os.path.dirname(sys.executable))
        shipped = bool(getattr(sys, "frozen", False))

    verdict: Dict[str, Any] = {
        "ok": True,
        "debugger": False,
        "checked": 0,
        "mismatches": [],
        "critical": [],
        "skipped": "",
    }

    if (
        not shipped
        and os.environ.get(SKIP_INTEGRITY_ENV, "").strip().lower()
        in {"1", "true", "yes", "on"}
    ):
        # Source runs only: a SHIPPED build ignores this switch, so an
        # environment variable can never disarm the anti-tamper check.
        verdict["skipped"] = f"{SKIP_INTEGRITY_ENV} is set"
        return verdict

    # A source checkout has no protected build to check - and the developer is
    # the debugger.  Only a frozen build is checked.
    if not shipped:
        verdict["skipped"] = "not a shipped build"
        return verdict

    if debugger_present():
        verdict["debugger"] = True
        if os.environ.get(ALLOW_DEBUGGER_ENV, "").strip().lower() not in {
            "1", "true", "yes", "on",
        }:
            verdict["ok"] = False
            return verdict

    relative = manifest_path(base)
    verdict["manifest_path"] = relative
    manifest = load_manifest(base)
    if manifest is None:
        # A shipped copy without any manifest has no protection at all.  It is
        # not "an old build": the release pipeline always writes one, and a
        # deleted manifest is exactly how a customer would try to disarm the
        # check.  A file that exists but cannot be read is tampering too - do
        # not silently fall back to the secondary copy in that case.
        verdict["ok"] = False
        if relative:
            verdict["unreadable_manifest"] = True
        else:
            verdict["missing_manifest"] = True
        return verdict

    # The manifest's own authenticity comes FIRST: without the seller's RSA
    # signature its file hashes prove nothing (an attacker edits the manifest
    # and the hashes together).  Fail closed on a missing or invalid sig.
    if not verify_manifest_signature(base, relative):
        verdict["ok"] = False
        verdict["unsigned_manifest"] = True
        return verdict

    unprotected = missing_critical(manifest)
    if unprotected:
        verdict["ok"] = False
        verdict["unprotected"] = unprotected

    mismatches, critical, checked = verify_manifest(manifest, base)
    verdict["checked"] = checked
    verdict["mismatches"] = mismatches
    verdict["critical"] = critical
    if critical:
        verdict["ok"] = False
    return verdict


def describe(verdict: Dict[str, Any]) -> str:
    """One line for the log / the self-test JSON (never raises)."""
    if verdict.get("skipped"):
        return f"integrity skipped ({verdict['skipped']})"
    if verdict.get("debugger"):
        return "integrity: a debugger is attached"
    if verdict.get("missing_manifest"):
        return (
            f"integrity: {MANIFEST_NAME} is missing - the licence core cannot "
            "be verified"
        )
    if verdict.get("unreadable_manifest"):
        return (
            f"integrity: {verdict.get('manifest_path') or MANIFEST_NAME} could "
            "not be read - the licence core cannot be verified"
        )
    if verdict.get("unsigned_manifest"):
        return (
            "integrity: the asset manifest is not signed by the seller - "
            "the installation cannot be trusted"
        )
    unprotected = verdict.get("unprotected") or []
    if unprotected:
        return (
            "integrity: the manifest does not protect "
            + ", ".join(str(unit) for unit in unprotected)
        )
    problems = verdict.get("mismatches") or []
    if problems:
        return (
            f"integrity: {len(problems)} file(s) changed after the build "
            f"({', '.join(problems[:4])}{'...' if len(problems) > 4 else ''})"
        )
    return f"integrity ok ({verdict.get('checked', 0)} files)"


__all__ = [
    "ALLOW_DEBUGGER_ENV",
    "INTERNAL_MANIFEST_NAME",
    "INTERNAL_SIG_NAME",
    "MANIFEST_NAME",
    "MANIFEST_SIG_NAME",
    "REQUIRED_CRITICAL",
    "SKIP_INTEGRITY_ENV",
    "build_manifest",
    "collect_files",
    "debugger_present",
    "describe",
    "load_manifest",
    "manifest_path",
    "manifest_signature_path",
    "missing_critical",
    "preflight",
    "read_manifest_file",
    "sha256_file",
    "spot_check",
    "verify_manifest",
    "verify_manifest_signature",
    "write_manifest",
]
