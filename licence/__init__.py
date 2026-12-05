"""
licence/
========

OrderCart's **one-time, key-based activation**.

The app no longer has a username / password.  A customer enters a licence key
``OC-XXXX-XXXX-XXXX`` (from the seller's KeyMaker tool) **once**; the app binds
it to this PC, remembers it, and checks it on every start against:

1. an Ed25519 signature (``licence/crypto.py``),
2. the expiry date baked into the licence,
3. this machine's device id (``licence/device.py``),
4. the seller's **signed ledger published through git**
   (``licence/remote.py``), which is what makes a revoke / extend reach the
   customer without shipping a new build.

Only the *verify* half of Ed25519 ships here — the signing key stays in
KeyMaker.  Nothing in this package imports ``requests`` / ``webview``; the
network is ``urllib``, imported lazily inside the fetch call, so importing
``main_web`` stays light.

Typical use::

    from licence import verifier_from_config

    checker = verifier_from_config(config, state_dir)
    checker.status()               # the activation screen
    checker.activate("OC-...")     # one time
"""

from __future__ import annotations

from typing import Any, Dict

from .crypto import (
    LICENSE_VERSION,
    hash_key,
    is_key_text,
    key_hint,
    normalize_key,
)
from .store import LicenceStore
from .verifier import LicenceVerifier, days_left, verifier_from_config

#: The seller's Ed25519 public key (base64, 32 bytes) — get it from
#: ``keymaker/public.key`` (``py -3.12 -m keymaker init`` prints it).
#:
#: While this is empty the app runs *unverified* (a developer build): activation
#: still stores the record, but no signature can be checked.  Paste the real key
#: here (or set ``licence.public_key`` in ``config.yaml``) before shipping.
#:
#: This is the *public* half only - it can verify a licence, never sign one.
#: The matching ``keymaker/private.key`` must never be committed or shipped.
#: Key id: 6837cbda1c0daee2
LICENCE_PUBLIC_KEY = "Ju7ZvcJad2BLdqd9OG8824sh7YXHQYdKTIYRKFAwMhg="

#: The raw GitHub URL of the published ledger.  KeyMaker writes
#: ``keymaker/licenses.json`` and commits it; the app reads it from ``main``.
LICENCE_LEDGER_URL = (
    "https://raw.githubusercontent.com/Annku-z00/OrderCart/main/keymaker/licenses.json"
)

__all__ = [
    "LICENCE_PUBLIC_KEY",
    "LICENCE_LEDGER_URL",
    "LICENSE_VERSION",
    "LicenceStore",
    "LicenceVerifier",
    "days_left",
    "hash_key",
    "is_key_text",
    "key_hint",
    "normalize_key",
    "verifier_from_config",
    "licence_summary",
]


def licence_summary(status: Dict[str, Any]) -> str:
    """One short human line for the terminal / log (never raises).

    Names the customer when the record has one, because the log line is how
    the seller confirms *which* licence a PC is running under.  The key itself
    is never printed — ``key_hint()`` is the most that appears anywhere.
    """
    if not isinstance(status, dict):
        return "No licence activated."
    if status.get("code") == "unconfigured" or (
        not status.get("activated") and not status.get("configured", True)
    ):
        return "No licence key in this build - licensing is not enforced."
    if not status.get("activated"):
        return "No licence activated."

    who = str(status.get("name") or "").strip()
    plan = str(status.get("plan") or "").strip()
    subject = who or "this PC"
    if plan:
        subject = f"{subject} ({plan})"

    if status.get("trusted"):
        if status.get("lifetime"):
            return f"Licence active - {subject}, lifetime."
        days = status.get("days_left")
        if isinstance(days, int):
            return f"Licence active - {subject}, {days} day(s) left."
        return f"Licence active - {subject}."
    return "Licence problem: " + str(status.get("reason") or "unknown")
