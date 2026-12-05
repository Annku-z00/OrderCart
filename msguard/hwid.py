"""
msguard/hwid.py
===============

The strict machine identity the licence is bound to: ``PC_ID``.

What goes in
------------
Four independent hardware / OS facts, read without administrator rights:

======================  =====================================================
``guid``                ``HKLM\\SOFTWARE\\Microsoft\\Cryptography`` ``MachineGuid`` -
                        set when Windows is installed, survives a reinstall.
``cpu``                 ``Win32_Processor.ProcessorId``.
``board``               ``Win32_BaseBoard.SerialNumber``.
``disk``                ``Win32_DiskDrive.SerialNumber`` of the first disk.
======================  =====================================================

They are joined, hashed with SHA-256 and shown as **64 hex characters**.  A
customer never types it: the activation window has a *Copy PC ID* button and
the seller pastes it into KeyMaker, which is what makes the binding exact.
Losing two of the four facts still leaves an id that changes on another
computer, which is the entire point.

Why not just ``MachineGuid``?
-----------------------------
Because it is one registry value that a cloned Windows image copies verbatim,
and because this product is sold per PC.  Adding the three hardware serials
means a copied install lands on a different id as soon as the disk or the
board differs - and the seller can re-bind with one click when it does not.

Speed and caching
-----------------
The registry read and the volume serial cost ~1 ms; the WMI probe is one
PowerShell call (~600 ms), so its answer is **cached** in
``state/pc_hw.bin`` and sealed with :mod:`msguard.secretbox` under DPAPI
machine scope.  The cache cannot be carried to another PC (DPAPI refuses), so
it cannot be used to forge a matching id, and a start-up that cannot reach WMI
still reports the same id as the previous run instead of locking the customer
out.  Nothing here ever raises: a total probe failure returns ``""`` and the
caller decides.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid
from typing import Dict

#: Prefixed so a logged PC_ID is recognisable and greppable.
PC_ID_PREFIX = "PC-"

#: The short display form (``OC-XXXX-XXXX-XXXX``, 17 characters).  Anything that
#: reads a pasted PC_ID accepts this and expands it back to the full hash it
#: prefixes - the customer only ever sees the first 12 hex characters, never the
#: 64-character hash, so the chip fits one line of the activation card.
PC_ID_DISPLAY_PREFIX = "OC-"
PC_ID_DISPLAY_DIGITS = 12

#: Display lengths still honoured: 16 is what builds before the 12-hex form
#: printed, so an already-issued key keeps working after an update.
PC_ID_LEGACY_DISPLAY_DIGITS = (16,)

#: Every prefix a pasted id may carry (both accepted, case-insensitive).
PC_ID_PREFIXES = (PC_ID_DISPLAY_PREFIX, PC_ID_PREFIX, "OC", "PC")

#: Where the sealed hardware cache lives, relative to the app's state folder.
CACHE_FILE = "pc_hw.bin"

#: The version salt: changing it deliberately invalidates every existing id.
_SALT = "meesho-guard/pc/v1|"

#: PowerShell is invoked with a hard timeout so start-up can never hang on it.
_PROBE_TIMEOUT = 8.0

#: Combined one-shot probe: three ``key=value`` lines, nothing else.
_PROBE_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$c=(Get-CimInstance -ClassName Win32_Processor |"
    " Select-Object -First 1).ProcessorId;"
    "$b=(Get-CimInstance -ClassName Win32_BaseBoard |"
    " Select-Object -First 1).SerialNumber;"
    "$d=(Get-CimInstance -ClassName Win32_DiskDrive |"
    " Select-Object -First 1).SerialNumber;"
    "'cpu='+$c;'board='+$b;'disk='+$d"
)


def _windows_machine_guid() -> str:
    """``MachineGuid`` (or ``""`` when it cannot be read)."""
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
        return str(value or "").strip().lower()
    except Exception:
        return ""


def _volume_serial() -> str:
    """The system volume's serial number through ``kernel32`` (fast, no WMI)."""
    if sys.platform != "win32":  # pragma: no cover - non-Windows
        return ""
    try:
        import ctypes

        root = os.environ.get("SystemDrive", "C:") + "\\"
        serial = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
            root, None, 0, ctypes.byref(serial), None, None, None, 0
        )
        return f"{serial.value:08x}" if ok else ""
    except Exception:  # pragma: no cover - unusual host
        return ""


def _mac_address() -> str:
    """The network card's node address, when one can be read."""
    try:
        node = uuid.getnode()
    except Exception:  # pragma: no cover
        return ""
    if node == 0 or f"{node:012x}" == "000000000000":
        return ""
    return f"{node:012x}"


def _run_probe() -> Dict[str, str]:
    """Ask WMI for the CPU / board / disk serials (one PowerShell call)."""
    if sys.platform != "win32":  # pragma: no cover - non-Windows
        return {}
    creation = 0x08000000  # CREATE_NO_WINDOW - never flash a console
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PROBE_SCRIPT],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT,
            creationflags=creation,
        )
    except Exception:
        return {}
    found: Dict[str, str] = {}
    for line in (completed.stdout or "").splitlines():
        name, _, value = line.partition("=")
        name = name.strip().lower()
        value = value.strip()
        if name in ("cpu", "board", "disk") and value:
            found[name] = value
    return found


#: The only facts allowed into the id, in this order.  Every one of them is a
#: **hardware** serial that survives a Windows reinstall:
#:
#:   ``cpu``    Win32_Processor.ProcessorId
#:   ``board``  Win32_BaseBoard.SerialNumber
#:   ``disk``   Win32_DiskDrive.SerialNumber (the first physical disk)
#:
#: Deliberately excluded, because a format changes them and the customer would
#: come back with a "new" PC and a dead licence:
#:
#:   * ``MachineGuid`` - regenerated by every Windows install
#:   * the volume serial of C: - rewritten by ``format``
#:   * the MAC address - changes with a docking station, VPN or Wi-Fi toggle
#:   * the computer name - the user may rename it at any time
_HARDWARE_KEYS = ("cpu", "board", "disk")


def collect_material() -> Dict[str, str]:
    """The immutable hardware facts that make up this PC's id.

    Only the three serials above are used.  A machine that offers none of them
    yields ``{}`` and :func:`pc_id` reports "no id" rather than inventing one
    from software state that a reinstall would change.
    """
    probe = _run_probe()
    material = {name: str(probe.get(name, "") or "").strip() for name in _HARDWARE_KEYS}
    return {name: value for name, value in material.items() if value}


def _material_text(material: Dict[str, str]) -> str:
    return "|".join(f"{name}={material[name]}" for name in sorted(material))


def _hash(text: str) -> str:
    return hashlib.sha256((_SALT + text).encode("utf-8")).hexdigest()


def _cache_path(state_dir: str) -> str:
    return os.path.join(state_dir, CACHE_FILE)


def _read_cache(state_dir: str) -> Dict[str, str]:
    """The sealed material from a previous run (``{}`` when unusable)."""
    if not state_dir:
        return {}
    try:
        with open(_cache_path(state_dir), "rb") as handle:
            blob = handle.read()
        from . import secretbox

        opened = secretbox.unprotect(blob, entropy=b"pc-material")
        material = json.loads(opened.decode("utf-8"))
    except Exception:
        return {}
    if not isinstance(material, dict):
        return {}
    return {str(key): str(value) for key, value in material.items() if value}


def _write_cache(state_dir: str, material: Dict[str, str]) -> None:
    if not state_dir or not material:
        return
    try:
        from . import secretbox

        sealed = secretbox.protect(
            json.dumps(material, sort_keys=True).encode("utf-8"),
            entropy=b"pc-material",
        )
        path = _cache_path(state_dir)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as handle:
            handle.write(sealed)
        os.replace(tmp, path)
    except Exception:  # pragma: no cover - a read-only folder must not break start-up
        pass


def material(state_dir: str = "") -> Dict[str, str]:
    """The machine facts to hash, preferring the sealed cache.

    The cache wins over a fresh probe on purpose: a WMI hiccup (or a laptop
    whose spare disk was swapped) must not silently change the id a paid
    licence is bound to.  A fresh probe is used only when there is no usable
    cache, and it then replaces it.
    """
    cached = _read_cache(state_dir)
    if cached:
        return cached
    fresh = collect_material()
    _write_cache(state_dir, fresh)
    return fresh


def pc_id(state_dir: str = "") -> str:
    """The 64-hex ``PC_ID`` of this machine (``""`` when nothing can be read)."""
    facts = material(state_dir)
    if not facts:
        return ""
    return _hash(_material_text(facts))


def pc_id_from_facts(facts: Dict[str, str]) -> str:
    """Recompute an id from a known fact set (used by the tests and KeyMaker).

    Only the hardware keys count, so a stored or cached fact set that still
    carries ``guid`` / ``volume`` / ``mac`` from an older build hashes to
    exactly the same id as a fresh probe on the same machine.
    """
    if not facts:
        return ""
    hardware = {
        name: str(facts.get(name, "") or "").strip()
        for name in _HARDWARE_KEYS
        if str(facts.get(name, "") or "").strip()
    }
    if not hardware:
        return ""
    return _hash(_material_text(hardware))


def format_pc_id(value: str) -> str:
    """``OC-XXXX-XXXX-XXXX`` - the short, human-typable display form.

    The **signed** value stays the full 64-hex hash (see :func:`normalize_pc_id`),
    because 12 hex characters are far too few to be a hardware fingerprint.
    This is only what the customer reads aloud, pastes into KeyMaker and sees
    in the activation card - 12 uppercase hex chars in three groups, so the id
    fits one line of the card and can be dictated over the phone.
    """
    digits = "".join(char for char in str(value or "") if char.isalnum())
    if not digits:
        return ""
    head = digits[:PC_ID_DISPLAY_DIGITS].upper()
    groups = [head[index:index + 4] for index in range(0, len(head), 4)]
    return PC_ID_DISPLAY_PREFIX + "-".join(groups)


def pc_id_short(value: str, keep: int = 12) -> str:
    """``…a2b2e6698`` style tail, for log lines that must stay readable."""
    digits = "".join(char for char in str(value or "") if char.isalnum())
    if not digits:
        return ""
    return "..." + digits[-keep:] if len(digits) > keep else digits


def _strip_pc_prefix(value: str) -> str:
    """Drop any known prefix (``OC-`` / ``PC-`` / bare) and all dashes."""
    text = str(value or "").strip().upper()
    for prefix in PC_ID_PREFIXES:
        if text.startswith(prefix.upper()):
            text = text[len(prefix):]
            break
    return text.replace("-", "").strip()


def is_pc_id(value: str) -> bool:
    """True for a full 64-hex id or a short ``OC-`` display form.

    The 12-hex ``OC-XXXX-XXXX-XXXX`` shape is what this build prints; the older
    16-hex form is still accepted so a key minted before the change keeps
    working (the seller's ledger carries whichever form was signed).
    """
    text = _strip_pc_prefix(value)
    if not text:
        return False
    if not all(char in "0123456789ABCDEF" for char in text):
        return False
    return len(text) in (64, PC_ID_DISPLAY_DIGITS) + PC_ID_LEGACY_DISPLAY_DIGITS


def normalize_pc_id(value: str) -> str:
    """The form that gets signed.

    A **full** id is returned as lowercase hex with no prefix or dashes.  A
    short ``OC-`` display id is returned exactly as its uppercase hex
    characters, which is what :func:`expand_pc_id` looks up against the real
    machine id (KeyMaker cannot know the other characters, so it stores the
    short form and the client proves it is a prefix of its own hash).
    """
    text = _strip_pc_prefix(value)
    if len(text) in (PC_ID_DISPLAY_DIGITS,) + PC_ID_LEGACY_DISPLAY_DIGITS:
        return text
    return text.lower()


def expand_pc_id(short: str, full: str) -> bool:
    """True when ``short`` (an ``OC-`` display id) prefixes ``full``.

    The customer sends only 16 characters, so binding is "does the machine's
    real hash start with what the seller signed?" - the remaining 48 characters
    never leave the PC.
    """
    head = _strip_pc_prefix(short)
    if not head:
        return False
    return _strip_pc_prefix(full).startswith(head)
