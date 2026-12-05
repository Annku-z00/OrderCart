"""
keymaker/crypto.py
==================

Licence crypto for OrderCart KeyMaker: a dependency-free Ed25519 (RFC 8032)
implementation and the ``OC-XXXX-XXXX-XXXX`` licence-key format.

Why hand-rolled?
    OrderCart must be able to *verify* a licence on the customer's machine.
    The app deliberately ships without a cryptography package (startup stays
    light), so the ~150 lines below keep both sides dependency-free and
    byte-for-byte identical.  It is the textbook RFC 8032 "ref10"-style
    extended-coordinate arithmetic; the RFC test vectors run in
    ``tests/test_keymaker.py`` and the output is cross-checked against the
    ``cryptography`` package whenever that happens to be installed.

Two different things are called "the key" in this tool:

* the **licence key** the customer types: ``OC-7K2Q-9XMP-4T6Z``.  Twelve
  characters from a look-alike-free alphabet (about 59 random bits) - easy to
  read over the phone, and far too short to carry a signature.
* the **signed licence**: a small JSON record ``{payload, signature}`` that
  binds that short licence key to the client name, plan, device id and expiry
  with an Ed25519 signature.  Only *hashes* of licence keys live in
  ``clients.json``; the signed record is exported on demand
  (``keymaker license <client>``) for the customer's machine, where OrderCart
  verifies it with the embedded ``public.key``.

Security notes
--------------
* The private key never leaves this folder (``private.key`` is git-ignored).
* The arithmetic is not constant-time.  That is acceptable here: the only
  secret is the seller's own signing key and the only local attacker who could
  time it already has file access.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from typing import Any, Dict, Sequence, Tuple

# ---------------------------------------------------------------------------
# Licence keys: OC-XXXX-XXXX-XXXX
# ---------------------------------------------------------------------------

KEY_PREFIX = "OC"

#: 30 characters - digits 2-9 plus the letters that cannot be confused with
#: them (no 0/O, no 1/I/L, no U).  A key can be dictated over the phone.
KEY_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
KEY_GROUP = 4
KEY_GROUPS = 3
KEY_BODY_LEN = KEY_GROUP * KEY_GROUPS

#: The canonical, fully formatted shape.
KEY_RE = re.compile(r"^OC-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}-[2-9A-HJKMNP-TV-Z]{4}$")


def generate_key() -> str:
    """Return a fresh, random licence key in ``OC-XXXX-XXXX-XXXX`` form.

    OrderCart KeyMaker itself derives its keys (see :func:`derive_key`) so the
    plain key never has to be stored.  This random generator is kept for tests
    and for any future "one-off key" use.
    """
    body = "".join(secrets.choice(KEY_ALPHABET) for _ in range(KEY_BODY_LEN))
    return format_key(body)


def derive_key(seed: bytes, client_id: str, version: int) -> str:
    """Derive a stable licence key from the private seed.

    The key is a deterministic function of ``(private key, client id, key
    version)``, which is what lets ``clients.json`` store **only the SHA-256
    hash**: ``generate-key`` simply bumps ``version`` and the old key stops
    being derivable, while ``keymaker license`` can rebuild the signed record
    later without ever persisting the plain key.

    Two different clients, or two versions of one client, can never collide.
    Unbiased: 60 bits are taken one 30-symbol alphabet step at a time, with
    bytes >= 240 rejected (240 = 8 * 30).
    """
    if len(seed) != 32:
        raise ValueError("an Ed25519 seed must be 32 bytes")
    material = f"ordercart/licence-key/v1|{client_id}|{int(version)}".encode("utf-8")
    block = hmac.new(seed, material, hashlib.sha256).digest()
    chars = []
    counter = 0
    while len(chars) < KEY_BODY_LEN:
        for byte in block:
            if len(chars) >= KEY_BODY_LEN:
                break
            if byte < 240:  # reject the biased tail: 240 = 8 * len(alphabet)
                chars.append(KEY_ALPHABET[byte % len(KEY_ALPHABET)])
        if len(chars) < KEY_BODY_LEN:
            counter += 1
            block = hmac.new(
                seed, material + counter.to_bytes(4, "big"), hashlib.sha256
            ).digest()
    return format_key("".join(chars))


def format_key(body: str) -> str:
    """Group a 12-character key body into the dashed display form."""
    body = (body or "").strip().upper()
    if len(body) != KEY_BODY_LEN:
        raise ValueError(f"a licence key body needs {KEY_BODY_LEN} characters")
    groups = [body[i:i + KEY_GROUP] for i in range(0, KEY_BODY_LEN, KEY_GROUP)]
    return f"{KEY_PREFIX}-" + "-".join(groups)


def normalize_key(text: str) -> str:
    """Accept a typed/pasted key and return the canonical form.

    Forgiving on input (spaces, lower case, missing dashes, a stray prefix)
    but strict on the alphabet, so ``oc 7k2q9xmp4t6z`` is accepted and a
    mistyped key is rejected instead of silently hashing to something else.
    """
    raw = re.sub(r"[^A-Za-z0-9]", "", text or "").upper()
    if raw.startswith(KEY_PREFIX):
        raw = raw[len(KEY_PREFIX):]
    if len(raw) != KEY_BODY_LEN or any(ch not in KEY_ALPHABET for ch in raw):
        raise ValueError("that is not an OC-XXXX-XXXX-XXXX licence key")
    return format_key(raw)


def hash_key(key: str) -> str:
    """SHA-256 of the canonical key - the only form ever written to disk."""
    return hashlib.sha256(normalize_key(key).encode("ascii")).hexdigest()


def key_hint(key: str) -> str:
    """``OC-****-****-7K2Q``: enough to recognise a key, not enough to use it."""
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


def generate_seed() -> bytes:
    """Return a new 32-byte Ed25519 private seed."""
    return secrets.token_bytes(32)


def public_key(seed: bytes) -> bytes:
    """Derive the 32-byte public key for a private ``seed``."""
    if len(seed) != 32:
        raise ValueError("an Ed25519 seed must be 32 bytes")
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return _encode_point(_scalar_mult(scalar, _BASE))


def sign(seed: bytes, message: bytes) -> bytes:
    """Return the 64-byte Ed25519 signature of ``message``."""
    if len(seed) != 32:
        raise ValueError("an Ed25519 seed must be 32 bytes")
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    prefix = digest[32:]

    public = _encode_point(_scalar_mult(scalar, _BASE))
    nonce = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    encoded_r = _encode_point(_scalar_mult(nonce, _BASE))
    challenge = int.from_bytes(
        hashlib.sha512(encoded_r + public + message).digest(), "little"
    ) % _L
    s = (nonce + challenge * scalar) % _L
    return encoded_r + s.to_bytes(32, "little")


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
# Signed licence record
# ---------------------------------------------------------------------------

#: Bumped when the signed payload shape changes; the app refuses unknown ones.
LICENSE_VERSION = 1


def license_payload(
    *,
    key: str,
    client_id: str,
    name: str,
    plan: str,
    device_id: str,
    issued_at: str,
    expires_at: str,
) -> Dict[str, Any]:
    """The facts a customer's OrderCart is allowed to trust."""
    return {
        "v": LICENSE_VERSION,
        "key": normalize_key(key),
        "client_id": client_id,
        "name": name,
        "plan": plan,
        "device_id": device_id or "",
        "issued_at": issued_at,
        "expires_at": expires_at or "",
    }


def canonical_json(payload: Dict[str, Any]) -> bytes:
    """Deterministic JSON bytes - the exact message that gets signed."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sign_license(seed: bytes, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Sign a licence payload and return the shippable ``{payload, signature}``."""
    signature = sign(seed, canonical_json(payload))
    return {
        "payload": payload,
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def verify_license(public: bytes, record: Dict[str, Any]) -> Tuple[bool, str]:
    """Check ``record`` against ``public``; return ``(ok, human reason)``."""
    if not isinstance(record, dict):
        return False, "licence record is not an object"
    payload = record.get("payload")
    signature = record.get("signature")
    if not isinstance(payload, dict):
        return False, "missing payload"
    if not isinstance(signature, str):
        return False, "missing signature"
    try:
        raw_signature = base64.b64decode(signature, validate=True)
    except Exception:
        return False, "signature is not valid base64"
    if payload.get("v") != LICENSE_VERSION:
        return False, f"unsupported licence version {payload.get('v')!r}"
    if not isinstance(payload.get("key"), str):
        return False, "payload has no licence key"
    if not verify(public, canonical_json(payload), raw_signature):
        return False, "signature does not match this public key"
    return True, "signature valid"


# ---------------------------------------------------------------------------
# Licence ledger - the online revocation list
# ---------------------------------------------------------------------------
#
# ``keymaker publish`` signs a *ledger* and commits it to the repository, where
# OrderCart fetches it from GitHub on every start.  A revocation therefore takes
# effect on the customer's machine without shipping a new build: the app sees
# the same kind of ``{payload, signature}`` envelope it already understands, so
# the verification code is shared with the licence record.
#
# The ledger is **public**, so it carries an entry per licence key hash and the
# status facts the app decides on - never the signing seed, never a private
# note.  ``name`` / ``plan`` / ``client_id`` are included because
# ``clients.json`` (which the same repository already commits) holds them, and
# the app shows the customer their own licence name after a key-only
# activation.  Keep this list in step with ``licence/crypto.verify_ledger``.

#: Marks the payload as a ledger rather than a single licence record.
LEDGER_KIND = "ordercart/licence-ledger"


def ledger_entry(
    *,
    key_hash: str,
    client_id: str,
    name: str,
    plan: str,
    status: str,
    issued_at: str,
    expires_at: str,
    device_id: str = "",
) -> Dict[str, Any]:
    """One ledger row: the hash of a licence key and the facts about it.

    ``device_id`` is the machine this licence is bound to (``""`` = not bound
    yet).  It has to travel with the key: the binding only lived in
    ``clients.json``, which the customer's app never reads, so a key-typed
    activation could be repeated on any number of PCs and ``reset-device``
    was invisible to the app.  The app now compares this value with its own
    device id (``licence/verifier.py``, ``_judge`` / ``_activate_with_key``).
    Older published ledgers simply have no such field and stay lenient.
    """
    return {
        "hash": str(key_hash or "").strip().lower(),
        "client_id": client_id or "",
        "name": name or "",
        "plan": plan or "",
        "status": (status or "").strip().lower(),
        "device_id": str(device_id or "").strip(),
        "issued_at": issued_at or "",
        "expires_at": expires_at or "",
    }


def ledger_payload(entries: Sequence[Dict[str, Any]], *, generated_at: str = "") -> Dict[str, Any]:
    """Wrap ledger rows in the signed payload shape the app expects."""
    return {
        "v": LICENSE_VERSION,
        "kind": LEDGER_KIND,
        "generated_at": generated_at or "",
        "entries": list(entries),
    }


def sign_ledger(seed: bytes, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Sign a ledger payload and return the shippable ``{payload, signature}``."""
    signature = sign(seed, canonical_json(payload))
    return {
        "payload": payload,
        "signature": base64.b64encode(signature).decode("ascii"),
    }
