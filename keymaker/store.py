"""
keymaker/store.py
=================

The client database (``clients.json``) and the local Ed25519 keypair.

What is stored
--------------
One JSON document holds every client.  Per client it keeps the contact
details, the plan, the lifecycle status, the bound device, the dates, notes,
and **only the SHA-256 hash** of the licence key (plus a 4-character hint so
the seller can recognise a key).  The plain key is derived from the private
seed on demand and is shown once at creation time - it is never written to
disk (see :func:`keymaker.crypto.derive_key`).

Keypair
-------
``private.key`` (seed, 0600, git-ignored) and ``public.key`` (safe to publish,
embed it in OrderCart).  Both are created on first use by
:meth:`ClientStore.ensure_keypair`.

Status is *derived*, never guessed: ``revoked`` wins, otherwise a past
``expires_at`` means ``expired``, otherwise ``active``.  The stored ``status``
field is refreshed on every mutation so the file stays readable.
"""

from __future__ import annotations

import base64
import calendar
import csv
import hashlib
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import crypto

#: Bumped if the on-disk shape changes incompatibly.
SCHEMA_VERSION = 1

#: The three plans the seller sells.  ``lifetime`` has no expiry date.
PLANS = ("monthly", "yearly", "lifetime")

#: How far a plan reaches from the day it is issued / renewed.
PLAN_PERIOD = {"monthly": (0, 1), "yearly": (1, 0), "lifetime": None}

#: The lifecycle states a client can be shown as.
STATUSES = ("active", "revoked", "expired")

#: ``clients.json`` filenames inside the KeyMaker home folder.
CLIENTS_FILE = "clients.json"
PRIVATE_KEY_FILE = "private.key"
PUBLIC_KEY_FILE = "public.key"

#: The signed online ledger ``keymaker publish`` writes and OrderCart fetches.
#: It is committed on purpose: the app reads it straight from GitHub.
LEDGER_FILE = "licenses.json"


class KeyMakerError(Exception):
    """Any expected, user-facing failure (bad input, missing client, ...)."""


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def today() -> date:
    """The current local date (patched by tests via the store clock)."""
    return datetime.now().date()


def parse_date(value: str) -> date:
    """Parse the ``YYYY-MM-DD`` dates used throughout the file."""
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise KeyMakerError(f"expected a date as YYYY-MM-DD, got {value!r}")


def add_months(value: date, months: int) -> date:
    """Add calendar months, clamping the day (Jan 31 + 1 month = Feb 28/29)."""
    index = value.month - 1 + int(months)
    year = value.year + index // 12
    month = index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def plan_expiry(plan: str, start: date) -> Optional[date]:
    """When a licence of ``plan`` issued on ``start`` runs out (None = never)."""
    period = PLAN_PERIOD.get(plan)
    if period is None:
        return None
    years, months = period
    return add_months(start, years * 12 + months)


# ---------------------------------------------------------------------------
# Device binding
# ---------------------------------------------------------------------------
#
# The customer's app reports ``d_<16 hex>`` (``licence/device.py``), and that
# exact string is what the published ledger carries next to the key hash.  The
# seller therefore has to be able to *bind* a key to a machine after issuing
# it - not only while adding the client - or the binding can never be fixed
# without deleting the customer and losing the history.
#
#: The shape ``licence/device.py`` produces, plus the looser values a seller
#: may paste from an old install (``PC-1``, a serial, a UUID).
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.:@-]{4,64}$")


def normalize_device_id(value: Any) -> str:
    """Clean a device id the seller typed/pasted; ``""`` means *unbound*.

    Forgiving about the paste - "Device ID: d_1a2b…" and a quoted value both
    work - but strict about the shape, because a typo here locks a paying
    customer out on their own machine with *"bound to another PC"*.
    """
    cleaned = str(value or "").strip().strip("\"'").strip()
    if not cleaned:
        return ""
    head, sep, tail = cleaned.partition(":")
    if sep and head.strip().lower().replace(" ", "") in ("device", "deviceid", "id"):
        cleaned = tail.strip()
    cleaned = cleaned.split()[0] if cleaned.split() else ""
    if not DEVICE_ID_RE.match(cleaned):
        raise KeyMakerError(
            f"{value!r} does not look like a device id - the app shows one like "
            "d_1a2b3c4d5e6f7a8b (ask the customer to press Copy device id)"
        )
    return cleaned


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


@dataclass
class Client:
    """One customer / one licence.  Field order is the JSON order."""

    id: str
    name: str
    contact: str = ""              # phone or e-mail, free text
    plan: str = "monthly"          # monthly | yearly | lifetime
    status: str = "active"         # active | revoked | expired (derived)
    device_id: str = ""            # bound machine, "" = not activated yet
    created_at: str = ""           # YYYY-MM-DD HH:MM:SS
    expires_at: str = ""           # YYYY-MM-DD, "" for lifetime
    notes: str = ""
    key_hash: str = ""             # SHA-256 of the licence key, never the key
    key_hint: str = ""             # OC-****-****-7K2Q
    key_version: int = 1           # bumped by generate-key (rotates the key)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Client":
        """Tolerant loader: unknown keys are ignored, missing ones default."""
        known = {f.name for f in fields(cls)}
        clean = {key: value for key, value in data.items() if key in known}
        for name in ("id", "name", "contact", "plan", "status", "device_id",
                     "created_at", "expires_at", "notes", "key_hash", "key_hint"):
            if name in clean and clean[name] is None:
                clean[name] = ""
        if "key_version" in clean:
            try:
                clean["key_version"] = int(clean["key_version"])
            except (TypeError, ValueError):
                clean["key_version"] = 1
        return cls(**clean)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


class ClientStore:
    """Load/save ``clients.json`` and own the signing keypair.

    ``clock`` is injectable so tests can travel in time without touching the
    real calendar.
    """

    def __init__(
        self,
        home: Path | str,
        *,
        clock: Optional[Callable[[], datetime]] = None,
        create_keypair: bool = True,
    ) -> None:
        self.home = Path(home).expanduser().resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.clock = clock or datetime.now
        self._clients: List[Client] = []
        self._meta: Dict[str, Any] = {}
        self.created_keypair = False
        if create_keypair:
            self.created_keypair = self.ensure_keypair()
        self.load()

    # -- paths -----------------------------------------------------------

    @property
    def clients_path(self) -> Path:
        return self.home / CLIENTS_FILE

    @property
    def private_key_path(self) -> Path:
        return self.home / PRIVATE_KEY_FILE

    @property
    def public_key_path(self) -> Path:
        return self.home / PUBLIC_KEY_FILE

    @property
    def ledger_path(self) -> Path:
        return self.home / LEDGER_FILE

    @property
    def clients(self) -> List[Client]:
        """Every client, in file order (use :meth:`list_clients` to sort)."""
        return list(self._clients)

    def _now(self) -> datetime:
        return self.clock()

    def _today(self) -> date:
        return self._now().date()

    # -- keypair ---------------------------------------------------------

    def ensure_keypair(self, *, overwrite: bool = False) -> bool:
        """Create ``private.key`` + ``public.key`` when missing.

        Returns True when a new keypair was written.  If a private key exists
        the public key is re-derived (and checked), never silently replaced:
        a mismatch means the two files belong to different keypairs, which
        would make every shipped licence unverifiable.
        """
        if overwrite:
            seed = crypto.generate_seed()
            self._write_keypair(seed)
            return True

        if self.private_key_path.exists():
            seed = self._read_seed()
            derived = crypto.public_key(seed)
            if not self.public_key_path.exists():
                self._write_public(derived)
            elif self._read_public() != derived:
                raise KeyMakerError(
                    "public.key does not match private.key - restore the "
                    "matching file or delete BOTH to start a new keypair"
                )
            return False

        seed = crypto.generate_seed()
        self._write_keypair(seed)
        return True

    def _write_keypair(self, seed: bytes) -> None:
        self._write_text(
            self.private_key_path,
            "# OrderCart KeyMaker - Ed25519 private signing key.\n"
            "# KEEP THIS FILE PRIVATE. It is git-ignored and must never be\n"
            "# shared, emailed or committed. Back it up somewhere safe.\n"
            f"# created: {self._now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"{base64.b64encode(seed).decode('ascii')}\n",
        )
        try:  # best effort on Windows; the file is already user-only there
            os.chmod(self.private_key_path, 0o600)
        except OSError:
            pass
        self._write_public(crypto.public_key(seed))

    def _write_public(self, public: bytes) -> None:
        self._write_text(
            self.public_key_path,
            "# OrderCart licence public key (Ed25519). Safe to publish.\n"
            "# Embed the base64 line below in OrderCart; it verifies licences.\n"
            f"# key id: {hashlib.sha256(public).hexdigest()[:16]}\n"
            f"{base64.b64encode(public).decode('ascii')}\n",
        )

    @staticmethod
    def _write_text(path: Path, text: str) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="ascii")
        os.replace(tmp, path)

    @staticmethod
    def _write_utf8(path: Path, text: str) -> None:
        """Same atomic write, but UTF-8.

        ``clients.json`` holds customer names and contacts, so it cannot go
        through the ascii writer (a Devanagari or Tamil name would raise
        ``UnicodeEncodeError``).  The signed ledger quotes those same names,
        so it uses this writer too.  The signature is over the *canonical*
        JSON, which is compared after parsing, so the file encoding is free.
        """
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)

    @staticmethod
    def _read_key_file(path: Path) -> bytes:
        """Read the base64 payload from a key file, ignoring # comments."""
        try:
            lines = path.read_text(encoding="ascii").splitlines()
        except OSError as exc:
            raise KeyMakerError(f"cannot read {path.name}: {exc}")
        payload = "".join(
            line.strip() for line in lines if line.strip() and not line.startswith("#")
        )
        try:
            raw = base64.b64decode(payload, validate=True)
        except Exception:
            raise KeyMakerError(f"{path.name} is not a valid base64 key file")
        return raw

    def _read_seed(self) -> bytes:
        seed = self._read_key_file(self.private_key_path)
        if len(seed) != 32:
            raise KeyMakerError("private.key is not a 32-byte Ed25519 seed")
        return seed

    def _read_public(self) -> bytes:
        public = self._read_key_file(self.public_key_path)
        if len(public) != 32:
            raise KeyMakerError("public.key is not a 32-byte Ed25519 public key")
        return public

    @property
    def private_key(self) -> bytes:
        """The signing seed.  Fails loudly - never fall back to a new key."""
        if not self.private_key_path.exists():
            raise KeyMakerError(
                "no private.key in this folder - run `keymaker init` first"
            )
        return self._read_seed()

    @property
    def public_key(self) -> bytes:
        return crypto.public_key(self.private_key)

    @property
    def key_id(self) -> str:
        """Short fingerprint of the public key (shown next to a release)."""
        try:
            return hashlib.sha256(self.public_key).hexdigest()[:16]
        except KeyMakerError:
            return ""

    def public_key_b64(self) -> str:
        """The one line OrderCart embeds (no comments)."""
        return base64.b64encode(self.public_key).decode("ascii")

    # -- persistence -----------------------------------------------------

    def load(self) -> None:
        """(Re)read clients.json from disk."""
        if not self.clients_path.exists():
            self._clients = []
            self._meta = {}
            return
        try:
            raw = json.loads(self.clients_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise KeyMakerError(
                f"{CLIENTS_FILE} is not valid JSON (line {exc.lineno}): {exc.msg}"
            )
        if isinstance(raw, list):  # accept a bare list from a hand edit
            records, meta = raw, {}
        elif isinstance(raw, dict):
            records, meta = raw.get("clients", []), {
                k: v for k, v in raw.items() if k != "clients"
            }
        else:
            raise KeyMakerError(f"{CLIENTS_FILE} must hold an object or a list")
        if not isinstance(records, list):
            raise KeyMakerError(f"{CLIENTS_FILE}: 'clients' must be a list")
        self._clients = [
            Client.from_dict(item) for item in records if isinstance(item, dict)
        ]
        self._meta = meta

    def save(self) -> None:
        """Atomically write the database (never leave a half-written file)."""
        payload = {
            "schema": SCHEMA_VERSION,
            "key_id": self.key_id,
            "updated_at": self._now().strftime("%Y-%m-%d %H:%M:%S"),
            "clients": [client.to_dict() for client in self._clients],
        }
        text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        tmp = self.clients_path.with_name(CLIENTS_FILE + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.clients_path)

    # -- status ----------------------------------------------------------

    def effective_status(self, client: Client) -> str:
        """``revoked`` beats ``expired`` beats ``active``."""
        if (client.status or "").strip().lower() == "revoked":
            return "revoked"
        if client.expires_at:
            try:
                if parse_date(client.expires_at) < self._today():
                    return "expired"
            except KeyMakerError:
                pass
        return "active"

    def refresh_statuses(self) -> bool:
        """Recompute the stored status fields; True when something changed."""
        changed = False
        for client in self._clients:
            status = self.effective_status(client)
            if client.status != status:
                client.status = status
                changed = True
        return changed

    def days_left(self, client: Client) -> Optional[int]:
        """Days until expiry (negative when overdue, None for lifetime)."""
        if not client.expires_at:
            return None
        try:
            return (parse_date(client.expires_at) - self._today()).days
        except KeyMakerError:
            return None

    def is_expiring(self, client: Client, days: int = 7) -> bool:
        """True for an active licence that runs out within ``days`` days."""
        if self.effective_status(client) != "active":
            return False
        left = self.days_left(client)
        return left is not None and 0 <= left <= days

    # -- lookup ----------------------------------------------------------

    def find(self, reference: str) -> Client:
        """Find one client by id, exact name, or a unique partial name/contact."""
        reference = (reference or "").strip()
        if not reference:
            raise KeyMakerError("a client name, id or contact is required")

        for client in self._clients:
            if client.id == reference:
                return client

        folded = reference.casefold()
        exact = [c for c in self._clients if c.name.casefold() == folded]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            raise KeyMakerError(
                f"{reference!r} matches {len(exact)} clients with the same name "
                f"({', '.join(c.id for c in exact)}) - use the id instead"
            )

        partial = [
            c for c in self._clients
            if folded in c.name.casefold()
            or (c.contact and folded in c.contact.casefold())
        ]
        if len(partial) == 1:
            return partial[0]
        if not partial:
            raise KeyMakerError(f"no client matches {reference!r}")
        raise KeyMakerError(
            f"{reference!r} matches several clients: "
            + ", ".join(f"{c.name} ({c.id})" for c in partial)
        )

    def get(self, client_id: str) -> Optional[Client]:
        return next((c for c in self._clients if c.id == client_id), None)

    # -- mutations -------------------------------------------------------

    def add_client(
        self,
        name: str,
        *,
        contact: str = "",
        plan: str = "monthly",
        notes: str = "",
        device_id: str = "",
        expires_at: Optional[str] = None,
        with_key: bool = True,
    ) -> Tuple[Client, Optional[str]]:
        """Create a client (and its first licence key) and save.

        Returns ``(client, plain_key)`` - the key is None with ``with_key=False``
        and is the only time the caller sees it.
        """
        name = (name or "").strip()
        if not name:
            raise KeyMakerError("client name is required")
        plan = (plan or "monthly").strip().lower()
        if plan not in PLANS:
            raise KeyMakerError(f"plan must be one of {', '.join(PLANS)}")

        created = self._now()
        if expires_at:
            expiry = parse_date(expires_at)
            expiry_text = expiry.isoformat()
        else:
            expiry = plan_expiry(plan, created.date())
            expiry_text = expiry.isoformat() if expiry else ""

        client = Client(
            id="c_" + secrets.token_hex(4),
            name=name,
            contact=(contact or "").strip(),
            plan=plan,
            status="active",
            device_id=normalize_device_id(device_id),
            created_at=created.strftime("%Y-%m-%d %H:%M:%S"),
            expires_at=expiry_text,
            notes=(notes or "").strip(),
            key_version=1,
        )
        client.status = self.effective_status(client)

        plain_key: Optional[str] = None
        if with_key:
            plain_key = crypto.derive_key(self.private_key, client.id, client.key_version)
            client.key_hash = crypto.hash_key(plain_key)
            client.key_hint = crypto.key_hint(plain_key)

        self._clients.append(client)
        self.save()
        return client, plain_key

    def generate_key(self, reference: str) -> Tuple[Client, str]:
        """Rotate a client's licence key; the previous key stops working."""
        client = self.find(reference)
        client.key_version = int(client.key_version or 0) + 1
        plain_key = crypto.derive_key(self.private_key, client.id, client.key_version)
        client.key_hash = crypto.hash_key(plain_key)
        client.key_hint = crypto.key_hint(plain_key)
        self.save()
        return client, plain_key

    def revoke(self, reference: str, reason: str = "") -> Client:
        """Mark a client revoked.  The key stays in the file for audit."""
        client = self.find(reference)
        client.status = "revoked"
        if reason.strip():
            stamp = self._now().strftime("%Y-%m-%d")
            note = f"Revoked {stamp}: {reason.strip()}"
            client.notes = (client.notes + "\n" + note).strip() if client.notes else note
        self.save()
        return client

    def restore(self, reference: str) -> Client:
        """Undo a revocation (an overdue licence comes back as ``expired``)."""
        client = self.find(reference)
        client.status = "active"
        client.status = self.effective_status(client)
        self.save()
        return client

    def extend(
        self,
        reference: str,
        *,
        days: Optional[int] = None,
        months: Optional[int] = None,
        until: Optional[str] = None,
        plan: Optional[str] = None,
    ) -> Tuple[Client, str]:
        """Renew a licence.  Returns ``(client, new expiry text)``.

        The new term starts from today or from the current expiry date,
        whichever is later, so renewing early never loses paid time.
        """
        client = self.find(reference)
        if plan is not None:
            plan = plan.strip().lower()
            if plan not in PLANS:
                raise KeyMakerError(f"plan must be one of {', '.join(PLANS)}")

        # lifetime never expires: make it so, and stop - a term would be a lie.
        if plan == "lifetime":
            client.plan = "lifetime"
            client.expires_at = ""
            client.status = self.effective_status(client)
            self.save()
            return client, "lifetime"
        if client.plan == "lifetime" and plan is None:
            raise KeyMakerError(
                "this is a lifetime licence - add --plan monthly|yearly to "
                "give it a term"
            )

        if days is not None and int(days) <= 0:
            raise KeyMakerError("--days must be a positive number")
        if months is not None and int(months) <= 0:
            raise KeyMakerError("--months must be a positive number")

        start = self._today()
        if client.expires_at:
            start = max(start, parse_date(client.expires_at))

        if until:
            new_expiry = parse_date(until)
            if new_expiry < self._today():
                raise KeyMakerError("--until is already in the past")
        elif days:
            new_expiry = start + timedelta(days=int(days))
        elif months:
            new_expiry = add_months(start, int(months))
        elif plan and plan != "lifetime":
            new_expiry = plan_expiry(plan, start)
        else:
            new_expiry = start + timedelta(days=30)

        if plan:
            client.plan = plan
        client.expires_at = new_expiry.isoformat()
        client.status = "active" if client.status != "revoked" else "revoked"
        self.save()
        return client, client.expires_at

    def reset_device(self, reference: str, *, new_key: bool = False) -> Tuple[Client, Optional[str]]:
        """Clear the bound device so the customer can activate elsewhere."""
        client = self.find(reference)
        client.device_id = ""
        plain_key = None
        if new_key:
            client.key_version = int(client.key_version or 0) + 1
            plain_key = crypto.derive_key(self.private_key, client.id, client.key_version)
            client.key_hash = crypto.hash_key(plain_key)
            client.key_hint = crypto.key_hint(plain_key)
        self.save()
        return client, plain_key

    def bind_device(self, reference: str, device_id: str) -> Client:
        """Bind a client's licence to one machine (the id the app shows).

        This is the missing half of :meth:`reset_device`: a key issued without
        a device id used to stay unbound forever, because the only way to set
        one was ``add-client --device-id``.  The binding is published with the
        ledger (``ledger_entry(device_id=...)``), which is what makes the app
        refuse the same key on a second PC.
        """
        client = self.find(reference)
        cleaned = normalize_device_id(device_id)
        if not cleaned:
            raise KeyMakerError(
                "a device id is required - ask the customer to press Copy "
                "device id in the app (use `reset-device` to unbind)"
            )
        client.device_id = cleaned
        self.save()
        return client

    def delete(self, reference: str) -> Client:
        """Remove the client from the database (the key hash goes with it)."""
        client = self.find(reference)
        self._clients = [c for c in self._clients if c.id != client.id]
        self.save()
        return client

    # -- queries ---------------------------------------------------------

    def list_clients(
        self,
        *,
        status: Optional[str] = None,
        expiring: Optional[int] = None,
    ) -> List[Client]:
        """Filtered, name-sorted list.  ``status`` may be ``all``/None."""
        result = list(self._clients)
        if status and status != "all":
            status = status.lower()
            if status not in STATUSES:
                raise KeyMakerError(
                    f"status must be one of all, {', '.join(STATUSES)}"
                )
            result = [c for c in result if self.effective_status(c) == status]
        if expiring is not None:
            result = [c for c in result if self.is_expiring(c, expiring)]
        return sorted(result, key=lambda c: (c.name.casefold(), c.id))

    def search(self, query: str) -> List[Client]:
        """Case-insensitive search over name, contact, id and notes."""
        query = (query or "").strip().casefold()
        if not query:
            return self.list_clients()
        hits = [
            c for c in self._clients
            if query in c.name.casefold()
            or query in (c.contact or "").casefold()
            or query in c.id.casefold()
            or query in (c.notes or "").casefold()
        ]
        return sorted(hits, key=lambda c: (c.name.casefold(), c.id))

    def expiring(self, days: int = 7) -> List[Client]:
        """Active licences that run out within ``days`` days (today included)."""
        return sorted(
            (c for c in self._clients if self.is_expiring(c, days)),
            key=lambda c: (c.expires_at, c.name.casefold()),
        )

    def expired(self) -> List[Client]:
        return sorted(
            (c for c in self._clients if self.effective_status(c) == "expired"),
            key=lambda c: (c.expires_at, c.name.casefold()),
        )

    def summary(self) -> Dict[str, int]:
        """Counts for the dashboard / alerts header."""
        counts = {status: 0 for status in STATUSES}
        for client in self._clients:
            counts[self.effective_status(client)] += 1
        counts["total"] = len(self._clients)
        counts["expiring"] = len(self.expiring(7))
        return counts

    # -- licence output --------------------------------------------------

    def license_key(self, client: Client) -> str:
        """Re-derive the client's current key from the private seed.

        Only used to build / verify the signed licence record - it is not
        printed by the list commands.
        """
        return crypto.derive_key(self.private_key, client.id, client.key_version)

    def license_record(self, reference: str) -> Dict[str, Any]:
        """Build and sign the shippable licence record for one client."""
        return self._license_record_for(self.find(reference))

    def _license_record_for(self, client: Client) -> Dict[str, Any]:
        if not client.key_hash:
            raise KeyMakerError(
                f"{client.name!r} has no licence key - run "
                f"`keymaker generate-key {client.id}`"
            )
        payload = crypto.license_payload(
            key=self.license_key(client),
            client_id=client.id,
            name=client.name,
            plan=client.plan,
            device_id=client.device_id,
            issued_at=client.created_at,
            expires_at=client.expires_at,
        )
        return crypto.sign_license(self.private_key, payload)

    def verify_client(self, reference: str) -> Tuple[Client, bool, List[str]]:
        """Check the client's signed licence against the public key.

        Returns ``(client, ok, notes)``.  ``ok`` means the signature is valid
        **and** the key hash in the file matches the signed key; notes also
        mention revocation / expiry because those are business decisions, not
        signature failures.
        """
        client = self.find(reference)
        notes: List[str] = []
        if not client.key_hash:
            return client, False, ["client has no licence key"]
        try:
            record = self._license_record_for(client)
        except KeyMakerError as exc:
            return client, False, [str(exc)]
        ok, message = crypto.verify_license(self.public_key, record)
        notes.append(message)
        if ok:
            signed_key = record["payload"]["key"]
            if crypto.hash_key(signed_key) != client.key_hash:
                ok = False
                notes.append("signed key does not match the stored hash")
        status = self.effective_status(client)
        if status == "revoked":
            notes.append("client is REVOKED - the app must refuse this licence")
        elif status == "expired":
            notes.append(f"licence expired on {client.expires_at}")
        return client, ok, notes

    # -- online ledger ---------------------------------------------------

    def ledger_entries(self) -> List[Dict[str, Any]]:
        """One row per client that has a licence key, in file order.

        A client without a key is skipped: there is nothing to look up by hash.
        The status is the *derived* one (revoked wins over expired), which is
        exactly what the app must compare against, and ``device_id`` ships with
        it so the app can tell *this* machine from the one the licence was
        bound to.
        """
        rows: List[Dict[str, Any]] = []
        for client in self._clients:
            if not client.key_hash:
                continue
            rows.append(
                crypto.ledger_entry(
                    key_hash=client.key_hash,
                    client_id=client.id,
                    name=client.name,
                    plan=client.plan,
                    status=self.effective_status(client),
                    device_id=client.device_id,
                    issued_at=client.created_at,
                    expires_at=client.expires_at,
                )
            )
        return rows

    def publish_ledger(self, path: Path | str | None = None) -> Path:
        """Sign the whole client list and write it as ``licenses.json``.

        This is the online half of the licence system: the file is committed and
        pushed, OrderCart downloads it from GitHub, and a ``revoke`` here takes
        effect on every customer machine on its next start - no rebuild.
        """
        entries = self.ledger_entries()
        payload = crypto.ledger_payload(
            entries, generated_at=self._now().replace(microsecond=0).isoformat()
        )
        document = crypto.sign_ledger(self.private_key, payload)
        target = Path(path).expanduser() if path else self.ledger_path
        self._write_utf8(
            target,
            json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        )
        return target

    def refresh_ledger(self) -> Optional[Path]:
        """Re-sign an **already published** ledger after a mutation.

        The customer's app never reads ``clients.json`` - the signed ledger is
        the only file it downloads.  So every command that changes a status has
        to re-sign it too, otherwise a ``revoke`` leaves the published list
        saying *active* and the key keeps working on every customer machine.

        A seller who never ran ``publish`` has no ledger, and this deliberately
        **does not create one**: creating it here would silently switch a
        local-only install over to the online check.  Returns the path when it
        was refreshed, else ``None``.
        """
        ledger = self.ledger_path
        if not ledger.exists():
            return None
        return self.publish_ledger(ledger)

    # -- export ----------------------------------------------------------

    def export_csv(self, path: Path | str) -> Path:
        """Write the client table to CSV (UTF-8 BOM so Excel opens it clean).

        Key hashes are intentionally left out: the export is for the seller's
        accountant / phone, not for verification.
        """
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        columns = [
            "id", "name", "contact", "plan", "status", "device_id",
            "created_at", "expires_at", "days_left", "key_hint", "notes",
        ]
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            for client in self.list_clients():
                row = {key: getattr(client, key) for key in columns if key != "days_left"}
                left = self.days_left(client)
                row["days_left"] = "" if left is None else left
                row["status"] = self.effective_status(client)
                writer.writerow(row)
        return target
