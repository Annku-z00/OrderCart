"""
licence/crypto.py
=================

The **customer side** of the OrderCart licence system: key formatting plus a
dependency-free Ed25519 verifier (RFC 8032).

This is deliberately the verification half of ``keymaker/crypto.py`` and
nothing more - the signing function is **not** shipped, because a customer
machine only ever needs to *check* a signature.  The key format, the canonical
JSON and the signed-record shape are byte-for-byte identical to KeyMaker, so a
record/ledger produced by the seller's tool verifies here unchanged.

What gets signed
----------------
Both documents have the same envelope::

    {"payload": {...}, "signature": "base64(64-byte Ed25519)"}

and the signature covers ``json.dumps(payload, sort_keys=True,
separators=(",", ":"))``.  Two payload kinds exist:

* a **licence record** (v1) - one customer, one key, one expiry;
* a **licence ledger** (``kind = "ordercart/licence-ledger"``) - the seller's
  whole list of ``sha256(key)`` hashes with their status, republished through
  git so a revocation can reach the customer.

The ledger is published in a public repository, so it carries **only what the
customer already holds**: the SHA-256 of a key (never the key itself), plus the
name / plan / dates that the key-only activation path has to display.  Those
same fields sit in ``keymaker/clients.json``, which is committed anyway, so the
ledger adds no exposure.  The private key never leaves the seller's machine -
without it nothing in this file can be forged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any, Dict, Optional, Tuple

# ---------------------------------------------------------------------------
# Licence keys: OC-XXXX-XXXX-XXXX  (identical to keymaker/crypto.py)
# ---------------------------------------------------------------------------

KEY_PREFIX = "OC"

#: 30 characters - digits 2-9 plus the letters that cannot be confused with
#: them (no 0/O, no 1/I/L, no U).  A key can be dictated over the phone.
KEY_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
KEY_GROUP = 4
KEY_GROUPS = 3
KEY_BODY_LEN = KEY_GROUP * KEY_GROUPS

#: The canonical, fully formatted shape.
KEY_RE = re.compile(
    r"^OC-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}$"
)


def format_key(body: str) -> str:
    """Group a 12-character key body into the dashed display form."""
    body = (body or "").strip().upper()
    if len(body) != KEY_BODY_LEN:
        raise ValueError(f"a licence key body needs {KEY_BODY_LEN} characters")
    groups = [body[i:i + KEY_GROUP] for i in range(0, KEY_BODY_LEN, KEY_GROUP)]
    return f"{KEY_PREFIX}-" + "-".join(groups)


def normalize_key(text: str) -> str:
    """Accept a typed/pasted key and return the canonical ``OC-XXXX-XXXX-XXXX``.

    Forgiving on input (spaces, lower case, missing dashes, a stray prefix)
    but strict on the alphabet, so a mistyped key is rejected instead of
    silently hashing to something else.
    """
    raw = re.sub(r"[^A-Za-z0-9]", "", text or "").upper()
    if raw.startswith(KEY_PREFIX):
        raw = raw[len(KEY_PREFIX):]
    if len(raw) != KEY_BODY_LEN or any(ch not in KEY_ALPHABET for ch in raw):
        raise ValueError("that is not an OC-XXXX-XXXX-XXXX licence key")
    return format_key(raw)


def is_key_text(text: str) -> bool:
    """True when ``text`` can be normalised into a licence key."""
    try:
        normalize_key(text)
    except ValueError:
        return False
    return True


def hash_key(key: str) -> str:
    """SHA-256 of the canonical key - the only form the ledger carries."""
    return hashlib.sha256(normalize_key(key).encode("ascii")).hexdigest()


def key_hint(key: str) -> str:
    """``OC-****-****-4T6Z``: enough to recognise a key, not enough to use it."""
    canonical = normalize_key(key)
    return f"{KEY_PREFIX}-****-****-{canonical[-4:]}"


# ---------------------------------------------------------------------------
# Ed25519 (RFC 8032) - pure Python, no third-party packages
# ---------------------------------------------------------------------------

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)  # sqrt(-1) mod p

#: The identity element in extended coordinates (X, Y, Z, T).
_IDENTITY = (0, 1, 1, 0)


def _recover_x(y: int, sign: int):
    """Recover the x coordinate for ``y`` (RFC 8032 section 5.1.3)."""
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _I % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _point_add(p, q):
    """Extended-coordinate point addition (Hisil-Wong-Carter-Dawson)."""
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * 2 * _D * t2 % _P
    d = z1 * 2 * z2 % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _point_double(p):
    """Extended-coordinate point doubling."""
    x1, y1, z1, _ = p
    a = x1 * x1 % _P
    b = y1 * y1 % _P
    c = 2 * z1 * z1 % _P
    h = (a + b) % _P
    e = (h - (x1 + y1) ** 2) % _P
    g = (a - b) % _P
    f = (c + g) % _P
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _scalar_mult(scalar: int, point):
    """Double-and-add scalar multiplication."""
    result = _IDENTITY
    while scalar > 0:
        if scalar & 1:
            result = _point_add(result, point)
        point = _point_double(point)
        scalar >>= 1
    return result


def _encode_point(point) -> bytes:
    x, y, z, _ = point
    z_inv = pow(z, _P - 2, _P)
    x = x * z_inv % _P
    y = y * z_inv % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode_point(data: bytes):
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


def _base_point():
    y = 4 * pow(5, _P - 2, _P) % _P
    x = _recover_x(y, 0)
    return (x, y, 1, x * y % _P)


_BASE = _base_point()


def verify(public: bytes, message: bytes, signature: bytes) -> bool:
    """True when ``signature`` is a valid Ed25519 signature of ``message``."""
    if len(public) != 32 or len(signature) != 64:
        return False
    point_a = _decode_point(public)
    point_r = _decode_point(signature[:32])
    if point_a is None or point_r is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    challenge = int.from_bytes(
        hashlib.sha512(signature[:32] + public + message).digest(), "little"
    ) % _L
    return _encode_point(_scalar_mult(s, _BASE)) == _encode_point(
        _point_add(point_r, _scalar_mult(challenge, point_a))
    )


# ---------------------------------------------------------------------------
# Public key handling
# ---------------------------------------------------------------------------

#: Bumped when the signed payload shape changes; an unknown version is refused.
LICENSE_VERSION = 1

#: Marker inside a ledger payload so a licence record can never be mistaken
#: for a ledger (or the other way round).
LEDGER_KIND = "ordercart/licence-ledger"


def decode_public_key(text: str) -> Optional[bytes]:
    """A base64 Ed25519 public key as 32 bytes, or ``None`` when unusable.

    ``#`` comments and surrounding whitespace are ignored, exactly like
    ``keymaker/public.key``.  A shorter/longer blob is rejected here rather
    than failing deep inside :func:`verify`.
    """
    cleaned = []
    for line in str(text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            cleaned.append(line)
    blob = "".join(cleaned)
    if not blob:
        return None
    try:
        raw = base64.b64decode(blob, validate=True)
    except Exception:
        return None
    return raw if len(raw) == 32 else None


def canonical_json(payload: Dict[str, Any]) -> bytes:
    """Deterministic JSON bytes - the exact message that gets signed."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def verify_document(
    public: Optional[bytes], record: Any
) -> Tuple[bool, str, Dict[str, Any]]:
    """Verify a ``{payload, signature}`` envelope; return ``(ok, reason, payload)``.

    Shared by the licence record and the ledger.  ``public`` may be ``None``
    (no key configured), in which case nothing is trusted.
    """
    if public is None:
        return False, "no licence public key is configured", {}
    if not isinstance(record, dict):
        return False, "signed document is not an object", {}
    payload = record.get("payload")
    signature = record.get("signature")
    if not isinstance(payload, dict):
        return False, "missing payload", {}
    if not isinstance(signature, str):
        return False, "missing signature", {}
    try:
        raw_signature = base64.b64decode(signature, validate=True)
    except Exception:
        return False, "signature is not valid base64", payload
    if payload.get("v") != LICENSE_VERSION:
        return False, f"unsupported licence version {payload.get('v')!r}", payload
    if not verify(public, canonical_json(payload), raw_signature):
        return False, "signature does not match the licence public key", payload
    return True, "signature valid", payload


def verify_license(public: Optional[bytes], record: Any) -> Tuple[bool, str]:
    """Check a licence record's signature; return ``(ok, human reason)``."""
    ok, reason, payload = verify_document(public, record)
    if ok and not isinstance(payload.get("key"), str):
        return False, "payload has no licence key"
    return ok, reason


def verify_ledger(
    public: Optional[bytes], document: Any
) -> Tuple[bool, str, Dict[str, Any]]:
    """Check a signed ledger; return ``(ok, reason, entries_by_hash)``."""
    ok, reason, payload = verify_document(public, document)
    if not ok:
        return False, reason, {}
    if payload.get("kind") != LEDGER_KIND:
        return False, "document is not a licence ledger", {}
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return False, "ledger has no entries list", {}
    by_hash: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        digest = str(entry.get("hash") or "").strip().lower()
        if len(digest) != 64:
            continue
        by_hash[digest] = entry
    return True, "ledger signature valid", by_hash
