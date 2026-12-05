"""
msguard/secretbox.py
====================

Small encrypted box for the local activation record.

Two back ends, picked automatically:

* **DPAPI** (Windows, the normal case) - ``CryptProtectData`` from
  ``crypt32.dll`` through ``ctypes``.  The key material is derived and kept by
  Windows, so the ciphertext can only be opened on this machine (and, with the
  machine-scope flag this module passes, by any Windows user on it - a licence
  bound to a PC must not break when the seller's customer adds an account).
  There is no key to steal from the app and no dependency to install.
* **Portable fallback** - a SHA-256 counter-mode keystream plus an
  HMAC-SHA256 tag, keyed from a secret the caller supplies (the app passes its
  ``PC_ID``).  It is weaker by construction - the secret lives in the process -
  but it still keeps the file from being read or edited by hand, and it keeps
  the tests and non-Windows machines working.

Both produce a self-describing blob: a 5-byte magic, then the payload.  A blob
written by one back end can be read on a machine where only the other is
available only when the fallback secret matches; a mismatch is reported as
:class:`BoxError`, never as a silent empty result.
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import os
import secrets
import sys
from typing import Any, Optional

#: ``MSGDB`` = a DPAPI blob, ``MSGB1`` = the portable fallback.
MAGIC_DPAPI = b"MSGDB"
MAGIC_PORTABLE = b"MSGB1"

#: DPAPI: never show UI, and keep the secret on this *machine*.
CRYPTPROTECT_UI_FORBIDDEN = 0x1
CRYPTPROTECT_LOCAL_MACHINE = 0x4

#: PBKDF2 work factor for the fallback (fast enough for start-up, ~5 ms).
PBKDF2_ROUNDS = 20000

_SALT_LEN = 16
_TAG_LEN = 32


class BoxError(ValueError):
    """Raised when a box cannot be opened (wrong machine, wrong key, damage)."""


# ---------------------------------------------------------------------------
# DPAPI
# ---------------------------------------------------------------------------
class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> Any:
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))


def _blob_bytes(blob: Any) -> bytes:
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        try:
            ctypes.windll.kernel32.LocalFree(blob.pbData)  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - best effort cleanup
            pass


def dpapi_available() -> bool:
    """True when ``crypt32`` can be loaded on this machine."""
    if sys.platform != "win32":
        return False
    try:
        ctypes.windll.crypt32  # type: ignore[attr-defined]
        return True
    except Exception:  # pragma: no cover - non-Windows or hardened host
        return False


def _dpapi_protect(data: bytes, entropy: bytes) -> Optional[bytes]:
    if not dpapi_available():
        return None
    try:
        out = _DataBlob()
        ok = ctypes.windll.crypt32.CryptProtectData(  # type: ignore[attr-defined]
            ctypes.byref(_blob(data)),
            "msguard",
            ctypes.byref(_blob(entropy)) if entropy else None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN | CRYPTPROTECT_LOCAL_MACHINE,
            ctypes.byref(out),
        )
        if not ok:
            return None
        return _blob_bytes(out)
    except Exception:  # pragma: no cover - a hostile / unusual host
        return None


def _dpapi_unprotect(blob: bytes, entropy: bytes) -> Optional[bytes]:
    if not dpapi_available():
        return None
    try:
        out = _DataBlob()
        ok = ctypes.windll.crypt32.CryptUnprotectData(  # type: ignore[attr-defined]
            ctypes.byref(_blob(blob)),
            None,
            ctypes.byref(_blob(entropy)) if entropy else None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN | CRYPTPROTECT_LOCAL_MACHINE,
            ctypes.byref(out),
        )
        if not ok:
            return None
        return _blob_bytes(out)
    except Exception:  # pragma: no cover
        return None


# ---------------------------------------------------------------------------
# Portable fallback: PBKDF2 + SHA-256 counter keystream + HMAC tag
# ---------------------------------------------------------------------------
def _derive(secret: bytes, entropy: bytes, salt: bytes) -> Any:
    material = hmac.new(secret, b"msguard/box/v1|" + entropy, hashlib.sha256).digest()
    stretched = hashlib.pbkdf2_hmac("sha256", material, salt, PBKDF2_ROUNDS, 64)
    return stretched[:32], stretched[32:64]


def _keystream(key: bytes, length: int) -> bytes:
    blocks = []
    counter = 0
    while sum(len(block) for block in blocks) < length:
        blocks.append(
            hashlib.sha256(key + counter.to_bytes(8, "big")).digest()
        )
        counter += 1
    return b"".join(blocks)[:length]


def _portable_secret(machine_secret: bytes) -> bytes:
    if machine_secret:
        return bytes(machine_secret)
    # Last resort: the machine's name, which at least keeps one PC's file from
    # opening on a differently-named one.  A caller that cares passes PC_ID.
    return os.environ.get("COMPUTERNAME", "unknown-pc").encode("utf-8")


def _portable_protect(data: bytes, entropy: bytes, machine_secret: bytes) -> bytes:
    salt = secrets.token_bytes(_SALT_LEN)
    enc_key, mac_key = _derive(_portable_secret(machine_secret), entropy, salt)
    stream = _keystream(enc_key, len(data))
    ciphertext = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(mac_key, MAGIC_PORTABLE + salt + ciphertext, hashlib.sha256).digest()
    return MAGIC_PORTABLE + salt + tag + ciphertext


def _portable_unprotect(blob: bytes, entropy: bytes, machine_secret: bytes) -> bytes:
    if len(blob) < len(MAGIC_PORTABLE) + _SALT_LEN + _TAG_LEN:
        raise BoxError("the activation record is truncated")
    salt = blob[5:5 + _SALT_LEN]
    tag = blob[5 + _SALT_LEN:5 + _SALT_LEN + _TAG_LEN]
    ciphertext = blob[5 + _SALT_LEN + _TAG_LEN:]
    enc_key, mac_key = _derive(_portable_secret(machine_secret), entropy, salt)
    expected = hmac.new(
        mac_key, MAGIC_PORTABLE + salt + ciphertext, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(tag, expected):
        raise BoxError("the activation record does not belong to this PC")
    stream = _keystream(enc_key, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def protect(
    data: bytes,
    *,
    entropy: bytes = b"",
    machine_secret: bytes = b"",
    prefer_dpapi: bool = True,
) -> bytes:
    """Encrypt ``data`` for this machine and return the blob to store.

    ``entropy`` is extra binding (DPAPI mixes it into the key), and
    ``machine_secret`` is what the portable fallback keys from - the app passes
    its ``PC_ID`` there so a copied state folder cannot be opened elsewhere.
    """
    payload = bytes(data)
    if prefer_dpapi:
        sealed = _dpapi_protect(payload, entropy)
        if sealed is not None:
            return MAGIC_DPAPI + sealed
    return _portable_protect(payload, entropy, machine_secret)


def unprotect(
    blob: bytes,
    *,
    entropy: bytes = b"",
    machine_secret: bytes = b"",
) -> bytes:
    """Open a blob written by :func:`protect`; raises :class:`BoxError`."""
    raw = bytes(blob or b"")
    if raw.startswith(MAGIC_DPAPI):
        opened = _dpapi_unprotect(raw[len(MAGIC_DPAPI):], entropy)
        if opened is None:
            # The file may have been written by the portable path on a build
            # without crypt32; fall through to that before giving up.
            if raw[5:].startswith(MAGIC_PORTABLE):
                return _portable_unprotect(raw[5:], entropy, machine_secret)
            raise BoxError("Windows cannot open this activation record here")
        return opened
    if raw.startswith(MAGIC_PORTABLE):
        return _portable_unprotect(raw, entropy, machine_secret)
    raise BoxError("this file is not an msguard activation record")


def backend() -> str:
    """``"dpapi"`` or ``"portable"`` - for the log line at start-up."""
    return "dpapi" if dpapi_available() else "portable"
