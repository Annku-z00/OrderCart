"""
msguard/ledger.py
=================

The signed ``licenses.json`` document - the only thing the customer app trusts.

Shape
-----
::

    {
      "kind": "msguard/license-ledger",
      "version": 1,
      "generated_at": "2026-11-10T11:17:32Z",
      "public_key_id": "a2b2e669823e4aa0",
      "rows": [ {...}, {...} ],
      "signature": "<base64 RSA-2048 / SHA-256>"
    }

and one row::

    {
      "key_hash": "kh_<64 hex>",     # SHA-256 of the canonical licence key
      "key_hint": "...B8ND",         # last group, for the customer's eyes
      "pc_id": "<64 hex>",           # the ONE machine this key runs on
      "customer": "Priya Sharma",
      "expiry": "2027-11-10",        # or "lifetime"
      "status": "active",            # or "revoked"
      "issued_at": "2026-11-10",
      "signature": "<base64>"        # over the canonical row message
    }

Two signatures, on purpose
--------------------------
* **Row signature** - ``RSA-SHA256(private, "PC_ID|Name|KEY|Expiry|Status")``.
  It commits to the *plain* licence key, so the published file carries only a
  hash and still proves "this key, on this PC".  A customer who edits
  ``pc_id`` / ``expiry`` / ``status`` cannot re-sign: they do not have the
  private key.  A row cannot be moved to another key either, because the key
  is inside the signed bytes.
* **Document signature** - ``RSA-SHA256(private, canonical_json(payload))``, so
  the whole list is authentic before any row is looked at (and a row cannot be
  quietly deleted from a copy the app might otherwise accept).

``key_hash`` is the reason the file can live in a public Git repository: the
repo hands out hashes and signatures, never a working key.  Even a copied row
is useless on another PC, because ``pc_id`` is both signed and compared.

Nothing in this module touches the network; :mod:`msguard.gitapi` publishes and
:mod:`client_guard.verifier` fetches.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional, Sequence, Tuple

from . import keyfmt, rsa
from .hwid import normalize_pc_id

#: Marks a document as a licence ledger rather than a bare row.
LEDGER_KIND = "msguard/license-ledger"

#: The document / row layout version this module writes and understands.
LEDGER_VERSION = 1

STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"

#: ``expiry`` value that means "never expires".
LIFETIME = "lifetime"

#: The statuses a row may carry.
STATUSES: Tuple[str, ...] = (STATUS_ACTIVE, STATUS_REVOKED)

#: What the app reports for a licence it could not confirm.
STATUS_UNKNOWN = "unknown"


class LedgerError(ValueError):
    """Raised when a ledger cannot be built or is structurally unusable."""


# ---------------------------------------------------------------------------
# Canonical text
# ---------------------------------------------------------------------------
def canonical_json(value: Any) -> bytes:
    """Stable bytes for signing: sorted keys, no whitespace, UTF-8."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def normalize_expiry(value: Any) -> str:
    """``lifetime`` stays ``lifetime``; a date becomes ``YYYY-MM-DD``."""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.lower() in ("lifetime", "life", "never", "forever"):
        return LIFETIME
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date().isoformat()
        except Exception:
            continue
    raise LedgerError(f"{text!r} is not a date or 'lifetime'")


def is_lifetime(expiry: Any) -> bool:
    try:
        return normalize_expiry(expiry) == LIFETIME
    except LedgerError:
        return False


def parse_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        normalized = normalize_expiry(text)
    except LedgerError:
        return None
    if not normalized or normalized == LIFETIME:
        return None
    return date.fromisoformat(normalized)


def days_left(expiry: Any, today: Optional[date] = None) -> Optional[int]:
    """Days until expiry; ``None`` for lifetime, negative once it has passed."""
    target = parse_date(expiry)
    if target is None:
        return None
    return (target - (today or date.today())).days


def expiry_from_now(days: int, today: Optional[date] = None) -> str:
    """``2027-11-10`` - today + ``days`` (the +30d / +1y buttons use this)."""
    return ((today or date.today()) + timedelta(days=int(days))).isoformat()


def canonical_message(
    pc_id: str,
    customer: str,
    license_key: str,
    expiry: str,
    status: str,
) -> bytes:
    """``PC_ID|Customer_Name|LICENSE_KEY|Expiry_Date|Status`` as UTF-8 bytes.

    This exact line is what the row signature commits to.  It is rebuilt by the
    customer app from *its* typed key plus the row's other fields, so the app
    never needs the plain key from the seller and the seller never stores it in
    the published file.
    """
    return "|".join(
        (
            normalize_pc_id(pc_id),
            str(customer or "").strip(),
            keyfmt.normalize_key(license_key),
            normalize_expiry(expiry),
            str(status or "").strip().lower(),
        )
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------
@dataclass
class LedgerRow:
    """One licence in the list, before or after signing.

    ``license_key`` is the **plain** key and lives only on the seller's side
    (and in the customer's own input box).  :meth:`to_dict` publishes the hash
    instead, so the repository never hands out a working key.
    """

    license_key: str
    pc_id: str
    customer: str
    expiry: str
    status: str = STATUS_ACTIVE
    issued_at: str = ""
    signature: str = ""
    notes: str = ""

    # -- derived -----------------------------------------------------------
    @property
    def key_hash(self) -> str:
        return keyfmt.key_hash(self.license_key)

    @property
    def key_hint(self) -> str:
        return keyfmt.key_hint(self.license_key)

    @property
    def message(self) -> bytes:
        """The canonical line the row signature covers."""
        return canonical_message(
            self.pc_id, self.customer, self.license_key, self.expiry, self.status
        )

    @property
    def lifetime(self) -> bool:
        return is_lifetime(self.expiry)

    @property
    def expired(self) -> bool:
        left = days_left(self.expiry)
        return left is not None and left < 0

    def to_dict(self) -> Dict[str, Any]:
        """The published (public) shape - no plain key, ever."""
        return {
            "key_hash": self.key_hash,
            "key_hint": self.key_hint,
            "pc_id": normalize_pc_id(self.pc_id),
            "customer": self.customer,
            "expiry": normalize_expiry(self.expiry),
            "status": self.status,
            "issued_at": self.issued_at,
            "notes": self.notes,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, row: Dict[str, Any], license_key: str = "") -> "LedgerRow":
        return cls(
            license_key=license_key,
            pc_id=normalize_pc_id(row.get("pc_id", "")),
            customer=str(row.get("customer", "")),
            expiry=normalize_expiry(row.get("expiry", "")),
            status=str(row.get("status", STATUS_ACTIVE)).strip().lower(),
            issued_at=str(row.get("issued_at", "")),
            signature=str(row.get("signature", "")),
            notes=str(row.get("notes", "")),
        )

    def sign(self, private_key: rsa.PrivateKey) -> "LedgerRow":
        """(Re-)sign this row in place.  Call it after *any* edit."""
        self.signature = rsa.sign_b64(private_key, self.message)
        return self


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------
def document_payload(
    rows: Sequence[Dict[str, Any]], generated_at: str = "", public_key_id: str = ""
) -> Dict[str, Any]:
    """The part of a ledger the document signature covers."""
    return {
        "kind": LEDGER_KIND,
        "version": LEDGER_VERSION,
        "generated_at": generated_at,
        "public_key_id": public_key_id,
        "rows": list(rows),
    }


def build_document(
    private_key: rsa.PrivateKey,
    rows: Sequence[LedgerRow],
    *,
    generated_at: str = "",
) -> Dict[str, Any]:
    """Sign every row, then the document, and return the shippable ``dict``."""
    published = []
    for row in rows:
        row.sign(private_key)
        published.append(row.to_dict())
    stamp = generated_at or datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = document_payload(published, stamp, private_key.public.key_id)
    document = dict(payload)
    document["signature"] = rsa.sign_b64(private_key, canonical_json(payload))
    return document


def dumps(document: Dict[str, Any]) -> str:
    """The text that gets committed - indented, UTF-8, one trailing newline."""
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def loads(text: str) -> Dict[str, Any]:
    """Parse ledger text, raising :class:`LedgerError` with a readable reason."""
    try:
        document = json.loads(str(text or "").lstrip("\ufeff"))
    except Exception as exc:
        raise LedgerError(f"the licence list is not valid JSON ({exc})") from exc
    if not isinstance(document, dict):
        raise LedgerError("the licence list is not a JSON object")
    kind = str(document.get("kind") or "")
    if kind and kind != LEDGER_KIND:
        raise LedgerError(f"this is not a {LEDGER_KIND} document ({kind})")
    if not isinstance(document.get("rows"), list):
        raise LedgerError("the licence list has no 'rows' array")
    return document


def verify_document(
    public_key: rsa.PublicKey, document: Dict[str, Any]
) -> Tuple[bool, str]:
    """Check the document signature; ``(ok, reason)`` and never raises."""
    if not isinstance(document, dict):
        return False, "the licence list is not an object"
    if str(document.get("kind") or "") != LEDGER_KIND:
        return False, "this file is not a Meesho Guard licence list"
    try:
        version = int(document.get("version") or 0)
    except Exception:
        return False, "the licence list version is unreadable"
    if version != LEDGER_VERSION:
        return False, f"licence list version {version} is not supported"
    if not isinstance(document.get("rows"), list):
        return False, "the licence list has no rows"
    signature = str(document.get("signature") or "")
    if not signature:
        return False, "the licence list is not signed"
    payload = {key: value for key, value in document.items() if key != "signature"}
    if not rsa.verify_b64(public_key, canonical_json(payload), signature):
        return False, "the licence list signature does not match this build's key"
    return True, "signature valid"


def verify_row(
    public_key: rsa.PublicKey, row: Dict[str, Any], license_key: str
) -> Tuple[bool, str]:
    """Check one row against the key the customer typed."""
    hint = keyfmt.key_hint(license_key)
    try:
        expected = keyfmt.key_hash(license_key)
    except keyfmt.KeyFormatError:
        return False, f"{license_key!r} is not a licence key"
    if str(row.get("key_hash") or "") != expected:
        return False, f"{hint} is not the key in this row"
    entry = LedgerRow.from_dict(row, license_key)
    if not entry.signature:
        return False, "this licence row is not signed"
    if not rsa.verify_b64(public_key, entry.message, entry.signature):
        return False, "this licence row's signature does not match"
    return True, "licence row valid"


# ---------------------------------------------------------------------------
# Look-ups
# ---------------------------------------------------------------------------
def find_row(document: Dict[str, Any], license_key: str) -> Optional[Dict[str, Any]]:
    """The row whose ``key_hash`` is this key's, or ``None``."""
    try:
        wanted = keyfmt.key_hash(license_key)
    except keyfmt.KeyFormatError:
        return None
    for row in document.get("rows") or []:
        if isinstance(row, dict) and str(row.get("key_hash") or "") == wanted:
            return row
    return None


def rows_for_pc(document: Dict[str, Any], pc_id: str) -> list:
    """Every row bound to ``pc_id``.

    The seller signs the **short** ``OC-XXXX-XXXX-XXXX`` display id — that is
    all the customer's activation card shows, and
    :func:`msguard.hwid.normalize_pc_id` stores it as-is — while this machine is
    identified by the full 64-hex hash.  So the match is the same **prefix** rule
    :func:`client_guard.verifier._pc_matches` uses everywhere else: a short
    signed id is satisfied by any machine whose hash starts with it.  A row may
    also carry a legacy full 64-hex hash, so the longer of the two is matched
    against the shorter, either way round.  This is what lets
    ``client_guard.verifier.Guard.auto_restore`` recover a licence after a
    Windows reformat, when the published row names the short id the seller was
    sent.
    """
    wanted = normalize_pc_id(pc_id)
    rows: list = []
    for row in document.get("rows") or []:
        if not isinstance(row, dict):
            continue
        row_pc = normalize_pc_id(row.get("pc_id", ""))
        if not row_pc or not wanted:
            continue
        # normalize_pc_id leaves the short form uppercase and the full form
        # lowercase, so compare on a common case or the prefix test misses.
        short, long = (
            (row_pc, wanted) if len(row_pc) <= len(wanted) else (wanted, row_pc)
        )
        if long.lower().startswith(short.lower()):
            rows.append(row)
    return rows
