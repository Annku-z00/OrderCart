"""
licence/device.py
=================

A stable **device id** for the one-machine binding.

The licence is activated once per PC.  The id is derived from the Windows
``MachineGuid`` (readable without administrator rights) and falls back to the
network card's node address on other systems, so it survives an app reinstall
but changes on another computer.  It is then reduced to a short, opaque string
(``d_<16 hex>``) - the seller sees the same value in ``clients.json``.

The app also caches the value in ``state/device.json``; that copy is used only
when the platform lookup fails, so a hostile edit of the cache cannot make one
machine look like two.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import uuid
from typing import Optional

DEVICE_FILE = "device.json"
DEVICE_PREFIX = "d_"


def _windows_machine_guid() -> str:
    """``HKLM\\SOFTWARE\\Microsoft\\Cryptography\\MachineGuid`` (or "")."""
    try:
        import winreg  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - not Windows
        return ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0),
        ) as handle:
            value, _kind = winreg.QueryValueEx(handle, "MachineGuid")
        return str(value or "")
    except Exception:
        return ""


def _raw_material() -> str:
    """The best stable per-machine string this platform can offer."""
    guid = _windows_machine_guid()
    if guid:
        return "win:" + guid.lower()
    node = ""
    try:
        node = f"{uuid.getnode():012x}"
    except Exception:
        node = ""
    return "node:{0}:{1}".format(node, platform.machine() or "")


def derived_device_id() -> str:
    """The device id this machine always reports (``""`` when unknowable)."""
    raw = _raw_material()
    # 000000000000 is what uuid.getnode() returns when it cannot read a MAC.
    if not raw or raw in ("node:000000000000:", "node:000000000000:x"):
        return ""
    digest = hashlib.sha256(("ordercart/device/v1|" + raw).encode("utf-8")).hexdigest()
    return DEVICE_PREFIX + digest[:16]


def _cache_path(state_dir: str) -> str:
    return os.path.join(state_dir, DEVICE_FILE)


def _read_cached(state_dir: str) -> str:
    try:
        with open(_cache_path(state_dir), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return ""
    value = str((data or {}).get("device_id") or "").strip()
    return value if value.startswith(DEVICE_PREFIX) else ""


def _write_cached(state_dir: str, value: str) -> None:
    path = _cache_path(state_dir)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"device_id": value}, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    except Exception:
        pass


def device_id(state_dir: Optional[str] = None) -> str:
    """The stable device id, caching it when ``state_dir`` is supplied."""
    derived = derived_device_id()
    if state_dir:
        cached = _read_cached(state_dir)
        if derived:
            if cached != derived:
                _write_cached(state_dir, derived)
            return derived
        if cached:
            return cached
    return derived or "unknown"
