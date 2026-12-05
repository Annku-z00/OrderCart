"""
msguard/rsa.py
==============

Dependency-free **RSA-2048** with the ``PKCS#1 v1.5 + SHA-256`` scheme, used by
both halves of the Meesho licence system:

* :mod:`admin_keymaker` holds the **private** key and signs a licence entry;
* :mod:`client_guard` holds **only the public** key and verifies it.

Why hand-rolled instead of ``cryptography``?
    Exactly the reason ``keymaker/crypto.py`` hand-rolls Ed25519: the customer
    build must start in ~340 ms and must not grow a 10 MB native dependency
    (plus its DLLs) just to check one signature.  Every function here is
    textbook RSA - modular exponentiation, EMSA-PKCS1-v1_5 encoding and a
    Miller-Rabin key generator - and ``tests/test_client_guard.py`` cross-checks
    it byte-for-byte against the ``cryptography`` package whenever that happens
    to be installed.

What is signed
--------------
The message is the canonical record line

    PC_ID|Customer_Name|LICENSE_KEY|Expiry_Date|Status

(see :func:`msguard.keyfmt.canonical_record`).  The signature is
``base64(RSA-SHA256(private, message))`` - RSA-2048 produces a 256-byte
signature, so nothing about the record can be edited without the private key.

Security notes
--------------
* Signing uses CRT (``dP``/``dQ``/``qInv``); the private key never leaves the
  seller's machine.
* Verification compares the recovered encoded message with
  :func:`hmac.compare_digest`, so a bit-flipped signature cannot slip through.
* Key generation is conservative (32 Miller-Rabin rounds on random bases) and
  takes a couple of seconds - it runs once, in the admin tool.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from math import gcd
from typing import Tuple

#: PKCS#1 v1.5 DigestInfo prefix for SHA-256 (RFC 8017, section 9.2, note 1).
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")

#: The modulus size both projects use.
DEFAULT_BITS = 2048

#: The public exponent every key this project generates uses.
DEFAULT_EXPONENT = 65537


class RsaError(ValueError):
    """Raised when a key or a signature cannot be parsed / produced."""


# ---------------------------------------------------------------------------
# Minimal DER encoding (just the pieces RSA keys need)
# ---------------------------------------------------------------------------
def _der_length(length: int) -> bytes:
    """DER length octets (definite form, short or long)."""
    if length < 0:
        raise RsaError("negative DER length")
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_tlv(tag: int, payload: bytes) -> bytes:
    return bytes([tag]) + _der_length(len(payload)) + payload


def _der_integer(value: int) -> bytes:
    """DER ``INTEGER`` - two's complement, minimal, positive only."""
    if value < 0:
        raise RsaError("RSA integers are not negative")
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der_tlv(0x02, raw)


def _der_sequence(*items: bytes) -> bytes:
    return _der_tlv(0x30, b"".join(items))


def _der_octets(data: bytes) -> bytes:
    return _der_tlv(0x04, data)


def _der_null() -> bytes:
    return b"\x05\x00"


def _read_tlv(data: bytes, pos: int = 0) -> Tuple[int, bytes, int]:
    """Read one DER TLV; returns ``(tag, value, next_pos)``."""
    if pos + 2 > len(data):
        raise RsaError("truncated DER")
    tag = data[pos]
    pos += 1
    first = data[pos]
    pos += 1
    if first & 0x80:
        count = first & 0x7F
        if count == 0 or pos + count > len(data):
            raise RsaError("bad DER length")
        length = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    else:
        length = first
    if pos + length > len(data):
        raise RsaError("truncated DER value")
    return tag, data[pos:pos + length], pos + length


def _as_int(tag: int, value: bytes) -> int:
    if tag != 0x02:
        raise RsaError("expected a DER INTEGER")
    return int.from_bytes(value, "big")


# ---------------------------------------------------------------------------
# PEM helpers
# ---------------------------------------------------------------------------
def _pem_encode(label: str, der: bytes) -> str:
    body = base64.b64encode(der).decode("ascii")
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN {0}-----\n{1}\n-----END {0}-----\n".format(
        label, "\n".join(lines)
    )


def _pem_decode(text: str) -> Tuple[str, bytes]:
    """Split a PEM document into ``(label, DER)``; bare base64 is accepted."""
    raw = str(text or "").strip()
    if not raw:
        raise RsaError("empty key")
    if "-----BEGIN" not in raw:
        try:
            return "", base64.b64decode("".join(raw.split()), validate=True)
        except Exception as exc:  # noqa: BLE001 - reported as a parse failure
            raise RsaError("not a PEM or base64 key") from exc
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("-----BEGIN "):
        raise RsaError("malformed PEM header")
    label = lines[0][len("-----BEGIN "):].rstrip("-").strip()
    body: list[str] = []
    for line in lines[1:]:
        if line.startswith("-----END"):
            break
        if line.startswith("#"):
            continue
        body.append(line)
    try:
        return label, base64.b64decode("".join(body), validate=True)
    except Exception as exc:  # noqa: BLE001
        raise RsaError("PEM body is not valid base64") from exc


# ---------------------------------------------------------------------------
# Key objects
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PublicKey:
    """An RSA public key (``n``, ``e``)."""

    n: int
    e: int = DEFAULT_EXPONENT

    @property
    def size_bytes(self) -> int:
        """Modulus length in bytes (256 for RSA-2048)."""
        return (self.n.bit_length() + 7) // 8

    @property
    def key_id(self) -> str:
        """A short stable fingerprint (first 16 hex of SHA-256 over n||e)."""
        blob = (
            self.n.to_bytes(self.size_bytes, "big")
            + self.e.to_bytes(max(1, (self.e.bit_length() + 7) // 8), "big")
        )
        return hashlib.sha256(blob).hexdigest()[:16]


@dataclass(frozen=True)
class PrivateKey:
    """An RSA private key, with the CRT parameters needed for fast signing."""

    n: int
    e: int
    d: int
    p: int
    q: int
    dp: int
    dq: int
    qinv: int

    @property
    def public(self) -> PublicKey:
        return PublicKey(self.n, self.e)

    @property
    def size_bytes(self) -> int:
        return (self.n.bit_length() + 7) // 8

    @property
    def key_id(self) -> str:
        return self.public.key_id


# ---------------------------------------------------------------------------
# PEM import / export
# ---------------------------------------------------------------------------
def public_to_pem(key: PublicKey) -> str:
    """``SubjectPublicKeyInfo`` PEM - what OpenSSL and ``cryptography`` expect."""
    pkcs1 = _der_sequence(_der_integer(key.n), _der_integer(key.e))
    spki = _der_sequence(
        bytes.fromhex("300d06092a864886f70d0101010500"),
        _der_tlv(0x03, b"\x00" + pkcs1),  # BIT STRING, 0 unused bits
    )
    return _pem_encode("PUBLIC KEY", spki)


def private_to_pem(key: PrivateKey) -> str:
    """PKCS#1 ``RSA PRIVATE KEY`` PEM (also re-readable by ``cryptography``)."""
    pkcs1 = _der_sequence(
        _der_integer(0),
        _der_integer(key.n),
        _der_integer(key.e),
        _der_integer(key.d),
        _der_integer(key.p),
        _der_integer(key.q),
        _der_integer(key.dp),
        _der_integer(key.dq),
        _der_integer(key.qinv),
    )
    return _pem_encode("RSA PRIVATE KEY", pkcs1)


def load_public_key(text: str) -> PublicKey:
    """Parse a public key from SPKI or PKCS#1 PEM / bare base64."""
    label, der = _pem_decode(text)
    tag, body, _next = _read_tlv(der, 0)
    if tag != 0x30:
        raise RsaError("public key is not a DER SEQUENCE")
    inner_tag, inner, after_inner = _read_tlv(body, 0)
    if inner_tag == 0x30 and "RSA PUBLIC" not in label.upper():
        # SubjectPublicKeyInfo: SEQUENCE { AlgorithmIdentifier, BIT STRING }
        bit_tag, bit, _ = _read_tlv(body, after_inner)
        if bit_tag != 0x03:
            raise RsaError("SubjectPublicKeyInfo has no BIT STRING")
        tag, body, _ = _read_tlv(bit[1:], 0)  # skip the unused-bits byte
        if tag != 0x30:
            raise RsaError("public key is not a DER SEQUENCE")
        inner_tag, inner, after_inner = _read_tlv(body, 0)
    n = _as_int(inner_tag, inner)
    e_tag, e_raw, _ = _read_tlv(body, after_inner)
    if e_tag != 0x02:
        raise RsaError("public key has no public exponent")
    return PublicKey(n, int.from_bytes(e_raw, "big"))


def load_private_key(text: str) -> PrivateKey:
    """Parse a private key from PKCS#1 or PKCS#8 PEM."""
    _label, der = _pem_decode(text)
    tag, body, _ = _read_tlv(der, 0)
    if tag != 0x30:
        raise RsaError("private key is not a DER SEQUENCE")
    first_tag, first, after_first = _read_tlv(body, 0)
    if first_tag != 0x02:
        raise RsaError("private key does not start with a version INTEGER")
    # PKCS#8 wraps the PKCS#1 key in an AlgorithmIdentifier SEQUENCE + OCTET
    # STRING; a bare PKCS#1 key continues with INTEGER n instead.
    second_tag, _second, _ = _read_tlv(body, after_first)
    if second_tag == 0x30:
        _alg_tag, _alg, after_alg = _read_tlv(body, after_first)
        octet_tag, octet, _ = _read_tlv(body, after_alg)
        if octet_tag != 0x04:
            raise RsaError("PKCS#8 key has no OCTET STRING body")
        inner_tag, body, _ = _read_tlv(octet, 0)
        if inner_tag != 0x30:
            raise RsaError("PKCS#8 body is not a PKCS#1 key")
    values = []
    pos = 0
    while pos < len(body):
        item_tag, item, pos = _read_tlv(body, pos)
        values.append(_as_int(item_tag, item))
    if len(values) < 9:
        raise RsaError("private key is missing CRT parameters")
    _version, n, e, d, p, q, dp, dq, qinv = values[:9]
    if p * q != n:
        raise RsaError("private key parameters are inconsistent")
    return PrivateKey(n=n, e=e, d=d, p=p, q=q, dp=dp, dq=dq, qinv=qinv)


# ---------------------------------------------------------------------------
# Signing / verification (RSASSA-PKCS1-v1_5 with SHA-256)
# ---------------------------------------------------------------------------
def _emsa_pkcs1_v15(message: bytes, size_bytes: int) -> bytes:
    """The exact ``EM`` block a PKCS#1 v1.5 signature commits to."""
    digest_info = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if size_bytes < len(digest_info) + 11:
        raise RsaError("modulus too small for a SHA-256 PKCS#1 v1.5 signature")
    padding = b"\xff" * (size_bytes - len(digest_info) - 3)
    return b"\x00\x01" + padding + b"\x00" + digest_info


def sign(key: PrivateKey, message: bytes) -> bytes:
    """Sign ``message`` and return the raw 256-byte RSA signature."""
    encoded = _emsa_pkcs1_v15(bytes(message), key.size_bytes)
    value = int.from_bytes(encoded, "big")
    if value >= key.n:
        raise RsaError("message does not fit the modulus")
    # CRT: m1 = m^dP mod p, m2 = m^dQ mod q, s = m2 + q*(qInv*(m1-m2) mod p)
    m1 = pow(value, key.dp, key.p)
    m2 = pow(value, key.dq, key.q)
    h = (key.qinv * (m1 - m2)) % key.p
    signature = m2 + key.q * h
    if pow(signature, key.e, key.n) != value:  # pragma: no cover - key sanity
        raise RsaError("CRT signature did not verify against the public key")
    return signature.to_bytes(key.size_bytes, "big")


def verify(key: PublicKey, message: bytes, signature: bytes) -> bool:
    """True when ``signature`` is a valid PKCS#1 v1.5 SHA-256 signature."""
    try:
        size_bytes = key.size_bytes
        if len(signature) != size_bytes:
            return False
        value = int.from_bytes(signature, "big")
        if value >= key.n or value <= 0:
            return False
        recovered = pow(value, key.e, key.n).to_bytes(size_bytes, "big")
        expected = _emsa_pkcs1_v15(bytes(message), size_bytes)
    except Exception:  # noqa: BLE001 - a bad input is simply "not valid"
        return False
    return hmac.compare_digest(recovered, expected)


def sign_b64(key: PrivateKey, message: bytes) -> str:
    """Sign and base64-encode - the form stored in ``licenses.json``."""
    return base64.b64encode(sign(key, message)).decode("ascii")


def verify_b64(key: PublicKey, message: bytes, signature_b64: str) -> bool:
    """Base64-tolerant wrapper around :func:`verify` (never raises)."""
    try:
        raw = base64.b64decode(str(signature_b64 or "").strip(), validate=True)
    except Exception:  # noqa: BLE001
        return False
    return verify(key, message, raw)


# ---------------------------------------------------------------------------
# Key generation
# ---------------------------------------------------------------------------
def _sieve(limit: int = 2000) -> Tuple[int, ...]:
    flags = bytearray([1]) * limit
    flags[0:2] = b"\x00\x00"
    for number in range(2, int(limit ** 0.5) + 1):
        if flags[number]:
            step = number
            flags[number * number::step] = bytearray(
                len(range(number * number, limit, step))
            )
    return tuple(index for index, flag in enumerate(flags) if flag)


#: Trial division by these kills ~80 % of candidates before any modexp runs.
_SMALL_PRIMES = _sieve(2000)


def is_probable_prime(candidate: int, rounds: int = 32) -> bool:
    """Miller-Rabin on random bases, after a cheap trial-division sieve."""
    if candidate < 2:
        return False
    for prime in _SMALL_PRIMES:
        if candidate == prime:
            return True
        if candidate % prime == 0:
            return False
    d = candidate - 1
    shift = 0
    while d % 2 == 0:
        d //= 2
        shift += 1
    for _ in range(rounds):
        base = secrets.randbelow(candidate - 3) + 2
        value = pow(base, d, candidate)
        if value in (1, candidate - 1):
            continue
        for _inner in range(shift - 1):
            value = pow(value, 2, candidate)
            if value == candidate - 1:
                break
        else:
            return False
    return True


def random_prime(bits: int, rounds: int = 32) -> int:
    """A random prime whose top two bits are set (so ``p*q`` has ``bits``)."""
    if bits < 16:
        raise RsaError("prime size is too small")
    while True:
        candidate = secrets.randbits(bits)
        candidate |= (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if any(candidate % prime == 0 for prime in _SMALL_PRIMES):
            continue
        if is_probable_prime(candidate, rounds):
            return candidate


def new_keypair(
    bits: int = DEFAULT_BITS, exponent: int = DEFAULT_EXPONENT
) -> Tuple[PrivateKey, PublicKey]:
    """Generate a fresh RSA key pair (a couple of seconds for 2048 bits)."""
    if bits < 1024 or bits % 2:
        raise RsaError("RSA modulus size must be an even number of 1024+ bits")
    half = bits // 2
    min_distance = 1 << (half - 100)
    while True:
        p = random_prime(half)
        q = random_prime(half)
        if p == q or abs(p - q) < min_distance:
            continue
        modulus = p * q
        if modulus.bit_length() != bits:
            continue
        lambda_n = (p - 1) * (q - 1) // gcd(p - 1, q - 1)
        if gcd(exponent, lambda_n) != 1:
            continue
        d = pow(exponent, -1, lambda_n)
        key = PrivateKey(
            n=modulus,
            e=exponent,
            d=d,
            p=p,
            q=q,
            dp=d % (p - 1),
            dq=d % (q - 1),
            qinv=pow(q, -1, p),
        )
        probe = b"meesho-guard key self test"
        if verify(key.public, probe, sign(key, probe)):
            return key, key.public
