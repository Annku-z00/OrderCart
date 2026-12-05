"""
msguard/keyfmt.py
=================

The licence key the customer types and the seller mints:
``MSH-7K2Q-9XMP-4T6Z-B8ND``.

* **Prefix** ``MSH`` - every key this product issues starts with it, so a key
  from another product is refused before any crypto runs.
* **Body** 16 characters of a 30-symbol alphabet.  The alphabet skips every
  pair that is easy to misread when a key is dictated over the phone or copied
  off a screenshot (``0/O``, ``1/I/L``, ``U/V``), which is why it is not
  base32.
* **Entropy** ``16 * log2(30)`` = 78.6 bits - well beyond guessing, and short
  enough to WhatsApp to a customer.

Everything is case-insensitive on the way in and uppercase on the way out, so
``msh-7k2q-9xmp-4t6z-b8nd`` and ``MSH7K2Q9XMP4T6ZB8ND`` are the same key.  The
**canonical** form (uppercase, dashed) is what gets signed and hashed; the
ledger stores only the hash, so the published file cannot be machine-gunned
into working keys.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from typing import Tuple

#: Every key this product issues starts with this.
KEY_PREFIX = "MSH"

#: No 0/O, no 1/I/L, no U - a key survives being read out loud.
KEY_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"

KEY_GROUP = 4
KEY_GROUPS = 4
KEY_BODY_LEN = KEY_GROUP * KEY_GROUPS

#: The canonical, fully formatted shape (what is signed and published hashed).
KEY_RE = re.compile(
    r"^MSH-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}"
    r"-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}$"
)

#: Anything a human might paste around the key before we clean it up.
_SEPARATORS_RE = re.compile(r"[\s\-_.]+")

#: What a licence-key hash is prefixed with, so a hash is never mistaken for
#: a key in a log file or in the ledger.
HASH_PREFIX = "kh_"


class KeyFormatError(ValueError):
    """Raised when text cannot be read as a licence key."""


def _clean(text: str) -> str:
    """Strip separators / the prefix and return the bare uppercase body."""
    raw = _SEPARATORS_RE.sub("", str(text or "")).upper()
    if raw.startswith(KEY_PREFIX):
        raw = raw[len(KEY_PREFIX):]
    return raw


def format_key(body: str) -> str:
    """Render a bare body as ``MSH-XXXX-XXXX-XXXX-XXXX``.

    Raises :class:`KeyFormatError` when the body is not 16 legal characters.
    """
    cleaned = str(body or "").strip().upper()
    if cleaned.startswith(KEY_PREFIX):
        cleaned = cleaned[len(KEY_PREFIX):]
    cleaned = _SEPARATORS_RE.sub("", cleaned)
    if len(cleaned) != KEY_BODY_LEN:
        raise KeyFormatError(
            f"a licence key body is {KEY_BODY_LEN} characters, got {len(cleaned)}"
        )
    bad = sorted({char for char in cleaned if char not in KEY_ALPHABET})
    if bad:
        raise KeyFormatError(
            "licence keys never contain {0}".format(" ".join(repr(c) for c in bad))
        )
    groups = [
        cleaned[index:index + KEY_GROUP]
        for index in range(0, KEY_BODY_LEN, KEY_GROUP)
    ]
    return KEY_PREFIX + "-" + "-".join(groups)


def new_key() -> str:
    """A fresh random licence key in canonical form."""
    body = "".join(secrets.choice(KEY_ALPHABET) for _ in range(KEY_BODY_LEN))
    return format_key(body)


def normalize_key(text: str) -> str:
    """Clean up typed / pasted text into canonical form or raise."""
    return format_key(_clean(text))


def is_valid_key(text: str) -> bool:
    """True when ``text`` reads as a licence key (never raises)."""
    try:
        normalize_key(text)
        return True
    except KeyFormatError:
        return False


def key_hash(text: str) -> str:
    """``kh_<64 hex>`` - the only form of a key the public ledger carries."""
    canonical = normalize_key(text)
    digest = hashlib.sha256(("msguard/key/v1|" + canonical).encode("utf-8"))
    return HASH_PREFIX + digest.hexdigest()


def key_hint(text: str) -> str:
    """``…-4T6Z`` - enough to recognise a key in a list, not enough to type it."""
    try:
        canonical = normalize_key(text)
    except KeyFormatError:
        return ""
    return "..." + canonical[-KEY_GROUP:]


def key_body(text: str) -> Tuple[str, ...]:
    """The four groups of a key, for display in four separate entry boxes."""
    canonical = normalize_key(text)
    return tuple(canonical[len(KEY_PREFIX) + 1:].split("-"))
