"""
keymaker/releases.py
====================

The shipping side of KeyMaker: turn a built ``OrderCart.exe`` into a
``version.json`` manifest the customer's app can read.

The manifest is checked into the repository (so
``raw.githubusercontent.com/<repo>/main/keymaker/version.json`` always points
at the current release) and contains exactly what an updater needs:

    version, released_at, download_url, file, size, sha256, changelog

The binary itself is **not** committed - it belongs in a GitHub Release.  The
default download URL follows GitHub's release-tag convention
(``.../releases/download/v<version>/<file>``) and can be overridden with
``--url`` (S3, a customer portal, ...).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from .store import KeyMakerError

#: Semantic version, no leading ``v`` in the file (tag it as ``v1.2.0``).
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

#: Same repository the OrderCart updater already uses (``updater.py``).
DEFAULT_REPO = "Annku-z00/OrderCart"
DEFAULT_URL = "https://github.com/{repo}/releases/download/v{version}/{filename}"

#: Where the manifest lives inside the KeyMaker home folder.
VERSION_FILE = "version.json"

_CHUNK = 1024 * 1024


def sha256_file(path: Path | str) -> str:
    """Stream a (possibly large) binary through SHA-256."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(_CHUNK), b""):
                digest.update(block)
    except OSError as exc:
        raise KeyMakerError(f"cannot read {path}: {exc}")
    return digest.hexdigest()


def default_download_url(
    version: str, filename: str, repo: str = DEFAULT_REPO
) -> str:
    """GitHub release asset URL for ``filename`` under tag ``v<version>``."""
    return DEFAULT_URL.format(repo=repo, version=version, filename=filename)


def _clean_version(version: str) -> str:
    text = (version or "").strip()
    if text.lower().startswith("v"):
        text = text[1:]
    if not VERSION_RE.match(text):
        raise KeyMakerError(
            f"version must look like 1.2.0 (got {version!r})"
        )
    return text


def build_manifest(
    *,
    version: str,
    file_path: Path | str,
    url: Optional[str] = None,
    repo: str = DEFAULT_REPO,
    changelog: str = "",
) -> Dict[str, Any]:
    """Hash ``file_path`` and build the version.json payload."""
    version = _clean_version(version)
    binary = Path(file_path).expanduser()
    if not binary.exists():
        raise KeyMakerError(f"file not found: {binary}")
    if not binary.is_file():
        raise KeyMakerError(f"not a file: {binary}")

    return {
        "version": version,
        "released_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "download_url": (url or default_download_url(version, binary.name, repo)),
        "file": binary.name,
        "size": binary.stat().st_size,
        "sha256": sha256_file(binary),
        "changelog": (changelog or "").strip(),
    }


def write_manifest(path: Path | str, manifest: Dict[str, Any]) -> Path:
    """Atomically write ``version.json`` (a crash cannot truncate the manifest)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    return target
