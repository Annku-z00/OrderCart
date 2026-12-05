"""
client_guard/pubkey.py
======================

The **public** half of the seller's RSA-2048 key, embedded in the app.

This constant is the whole security model on the customer's side: a ledger row
that does not verify against this key is ignored, no matter how correct it
looks.  It is generated once by ``tools/generate_msguard_keys.py``, which writes
``client_guard/pubkey.py`` (this file), ``msguard_keys/public.pem`` and the
private half into ``admin_keymaker/private.key`` (git-ignored, never shipped).

Until the real key is generated the constant is empty and
:func:`is_configured` reports ``False``; the app then runs **unlocked** so a
developer build is never bricked by a missing key (``Guard.status()`` says so in
its ``reason``, and the log carries ``event=msguard_not_configured``).
"""

from __future__ import annotations

import threading
from typing import Optional

from msguard import rsa

#: ``-----BEGIN PUBLIC KEY-----`` PEM, replaced by the generator.
PUBLIC_KEY_PEM = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA1LZW8yqfu0+pTMXBUIBP
HFwJu/0raQStEMUcc3dkpwbM07HGJYB1Ix5v1ihUUzy4/J+8g43V4jtH/RgNPm7w
xa3r7BRZDY4AA06HSY3I+Mu86o7LHKaN8Fv5gkLATOROAMZEv+Gh0HDWJSx9gmwX
d/4kBujW4Tq6U6S9u7o/BdijfJes9e0/s47e8dDW16xlkYbZZukozz6CXycs49nE
iQJuWrgf02NQpvUm4HOb8mjjEQuWA1/0myJjHnUt7KnZy2Ajsv6jZ0hkJ5P9nBXV
eQXXPj6cPUDD4J0ys8EtEOzuoxfmW71f0wFiD/pvdnsO9swOmNtGKLyXIRoaIFPV
awIDAQAB
-----END PUBLIC KEY-----
"""

#: The seller's **secret Gist** - the online licence database the customer app
#: reads (see :mod:`msguard.gist`).  It is unlisted, not private: a read needs
#: this id and nothing else, which is why no token ships in the app.
GIST_ID = "a80ca055e78d08bac743be575472aa5b"

#: The file inside that Gist which carries the signed ledger document.
GIST_FILE = "gistfile1.txt"

#: Fallback for a build configured to read a repository file instead.  Only
#: used when ``licence.msguard_gist`` is explicitly set to an empty string.
LEDGER_REPO = "Annku-z00/MeeshoGuard"

#: The ledger file inside that repository, and the branch it lives on.
LEDGER_PATH = "licenses.json"
LEDGER_BRANCH = "main"

_LOCK = threading.Lock()
_CACHED: Optional[rsa.PublicKey] = None
_CACHED_TEXT = ""
_FAILED = False


def is_configured() -> bool:
    """True once the generator has embedded a real key."""
    return bool(str(PUBLIC_KEY_PEM or "").strip())


def public_key() -> Optional[rsa.PublicKey]:
    """The parsed public key, or ``None`` when no key is embedded yet."""
    global _CACHED, _CACHED_TEXT, _FAILED
    text = str(PUBLIC_KEY_PEM or "").strip()
    if not text:
        return None
    with _LOCK:
        if _CACHED is not None and _CACHED_TEXT == text:
            return _CACHED
        if _FAILED and _CACHED_TEXT == text:
            return None
        try:
            _CACHED = rsa.load_public_key(text)
            _CACHED_TEXT = text
        except Exception:
            _CACHED = None
            _CACHED_TEXT = text
            _FAILED = True
            return None
        return _CACHED


def key_id() -> str:
    """The short ``key_id`` of the embedded key (``""`` when unconfigured)."""
    key = public_key()
    return key.key_id if key is not None else ""


def ledger_location() -> str:
    """``gist:<id>:<file>`` - one readable string for logs and the UI."""
    return f"gist:{GIST_ID}:{GIST_FILE}"
