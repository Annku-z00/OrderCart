"""
admin_keymaker/store.py
=======================

The seller's side of the licence system: ``admin_keymaker/clients.json``.

Every customer row is a plain ``dict``::

    {"key": "MSH-…", "customer": "Priya Sharma", "pc_id": "<64 hex>",
     "expiry": "2027-11-10", "status": "active", "notes": "",
     "issued_at": "2026-11-10", "created_at": "…", "updated_at": "…"}

``clients.json`` is the only place the **plain licence key** is written on the
seller's machine, which is why it is git-ignored: :mod:`msguard.ledger` puts a
``key_hash`` in the published file instead, so the repository never hands out a
working key.

Turning the list into the published document is one call -
:meth:`AdminStore.ledger_text` - and the private key never leaves the machine
(:meth:`AdminStore.private_key` reads ``private.pem`` next to this file).

Nothing here touches the network: :mod:`msguard.gitapi` publishes.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, List, Optional

from msguard import keyfmt, ledger, nettime, rsa
from msguard.hwid import PC_ID_DISPLAY_DIGITS, normalize_pc_id

#: The seller's client list (plain keys - never commit it).
CLIENTS_FILE = "clients.json"

#: The signing key written by ``tools/generate_msguard_keys.py``.
PRIVATE_FILE = "private.pem"

#: Layout version of ``clients.json``.
STORE_VERSION = 1

#: Fields a client dict always carries.
FIELDS = (
    "key", "customer", "pc_id", "expiry", "status", "notes",
    "issued_at", "created_at", "updated_at",
)


class AdminError(ValueError):
    """A refusal the GUI shows verbatim (bad PC ID, unknown row, no key file)."""


def _moment() -> str:
    return nettime.stamp()


class AdminStore:
    """Read/write the seller's client list and sign the ledger from it."""

    def __init__(self, folder: str = "") -> None:
        self.folder = str(
            folder or os.path.join(os.path.dirname(os.path.abspath(__file__)))
        )
        self._lock = threading.RLock()
        self._private: Optional[rsa.PrivateKey] = None

    # -- paths ------------------------------------------------------------
    @property
    def clients_path(self) -> str:
        return os.path.join(self.folder, CLIENTS_FILE)

    @property
    def private_path(self) -> str:
        return os.path.join(self.folder, PRIVATE_FILE)

    @property
    def has_private_key(self) -> bool:
        return os.path.isfile(self.private_path)

    # -- load / save ------------------------------------------------------
    def load(self) -> Dict[str, Any]:
        """The stored document, or a fresh one when the file is missing."""
        with self._lock:
            try:
                with open(self.clients_path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except FileNotFoundError:
                return {"version": STORE_VERSION, "clients": []}
            except Exception as exc:
                raise AdminError(f"clients.json could not be read ({exc})") from exc
        if not isinstance(data, dict):
            raise AdminError("clients.json is not a JSON object")
        clients = data.get("clients")
        if not isinstance(clients, list):
            clients = []
        data["clients"] = [self._clean(row) for row in clients if isinstance(row, dict)]
        data.setdefault("version", STORE_VERSION)
        return data

    def save(self, data: Dict[str, Any]) -> None:
        """Atomic write (``.tmp`` + replace) so a crash cannot truncate the file."""
        payload = {
            "version": STORE_VERSION,
            "updated_at": _moment(),
            "clients": list((data or {}).get("clients") or []),
        }
        folder = os.path.dirname(self.clients_path) or "."
        os.makedirs(folder, exist_ok=True)
        temporary = self.clients_path + ".tmp"
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, self.clients_path)

    @staticmethod
    def _clean(row: Dict[str, Any]) -> Dict[str, Any]:
        """Normalise the fields a row must have (older files may be short)."""
        out = {name: str(row.get(name) or "") for name in FIELDS}
        out["status"] = out["status"].strip().lower() or ledger.STATUS_ACTIVE
        try:
            out["expiry"] = ledger.normalize_expiry(out["expiry"]) or ledger.expiry_from_now(30)
        except ledger.LedgerError:
            out["expiry"] = ledger.expiry_from_now(30)
        return out

    @property
    def clients(self) -> List[Dict[str, Any]]:
        return self.load().get("clients") or []

    # -- lookups ----------------------------------------------------------
    @staticmethod
    def hash_of(row: Dict[str, Any]) -> str:
        """The ``key_hash`` of a row (``""`` for a damaged / empty key)."""
        try:
            return keyfmt.key_hash(str(row.get("key") or ""))
        except Exception:
            return ""

    def find(self, needle: Any) -> List[Dict[str, Any]]:
        """Rows matching a key, ``key_hint``, customer name or PC ID."""
        text = str(needle or "").strip().lower()
        if not text:
            return list(self.clients)
        digits = normalize_pc_id(text)
        out = []
        for row in self.clients:
            haystack = " ".join(
                (str(row.get("key") or ""), str(row.get("customer") or ""),
                 str(row.get("pc_id") or ""), keyfmt.key_hint(row.get("key") or ""))
            ).lower()
            row_pc = normalize_pc_id(row.get("pc_id") or "").lower()
            if text in haystack or (digits and digits.lower() in row_pc):
                out.append(row)
        return out

    def by_key(self, license_key: Any) -> Optional[Dict[str, Any]]:
        """The row for a licence key (compared by hash, case-insensitive)."""
        wanted = keyfmt.key_hash(license_key)
        for row in self.clients:
            if self.hash_of(row) == wanted:
                return row
        return None

    def _require(self, license_key: Any) -> Dict[str, Any]:
        row = self.by_key(license_key)
        if row is None:
            raise AdminError("that licence key is not in the list")
        return row

    def _apply(self, row: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
        """Write ``fields`` into ``row``, bump ``updated_at`` and save."""
        with self._lock:
            data = self.load()
            for index, existing in enumerate(data["clients"]):
                if self.hash_of(existing) == self.hash_of(row):
                    fields["updated_at"] = _moment()
                    data["clients"][index] = {**existing, **fields}
                    self.save(data)
                    return data["clients"][index]
        raise AdminError("that licence key is not in the list")

    # -- mutations --------------------------------------------------------
    @staticmethod
    def check_pc_id(value: Any) -> str:
        """``OC-…`` / hex / empty -> normalised id; raises on a half-typed id.

        Two forms are accepted, because the seller is pasted whatever the
        customer's activation card shows:

        * the short display id ``OC-XXXX-XXXX-XXXX-XXXX`` (16 hex) - what the
          card shows now; it is stored **as-is** and the client proves it is a
          prefix of its own full hash;
        * a legacy full 64-hex id, stored lowercase with no prefix.
        """
        text = str(value or "").strip()
        if not text:
            return ""
        digits = normalize_pc_id(text)
        hex_chars = set("0123456789abcdef")
        if len(digits) == PC_ID_DISPLAY_DIGITS and all(
            char.lower() in hex_chars for char in digits
        ):
            return digits
        if len(digits) != 64 or any(char.lower() not in hex_chars for char in digits):
            raise AdminError(
                "the PC ID must be the short value the customer sees in "
                "OrderCart (OC-XXXX-XXXX-XXXX-XXXX), or left empty until "
                "they send it"
            )
        return digits

    def add(
        self,
        customer: str,
        pc_id: str = "",
        *,
        expiry: str = "",
        days: int = 365,
        notes: str = "",
        license_key: str = "",
    ) -> Dict[str, Any]:
        """Issue a new key; ``days`` is used only when ``expiry`` is empty."""
        name = " ".join(str(customer or "").split())
        if not name:
            raise AdminError("the customer's name is required")
        key = keyfmt.normalize_key(license_key) if license_key else keyfmt.new_key()
        if not keyfmt.is_valid_key(key):
            raise AdminError("that licence key is not a valid MSH-… key")
        try:
            when = ledger.normalize_expiry(expiry) if str(expiry or "").strip() else (
                ledger.expiry_from_now(int(days))
            )
        except ledger.LedgerError as exc:
            raise AdminError(str(exc)) from exc
        moment = _moment()
        row = {
            "key": key,
            "customer": name,
            "pc_id": self.check_pc_id(pc_id),
            "expiry": when,
            "status": ledger.STATUS_ACTIVE,
            "notes": str(notes or ""),
            "issued_at": moment[:10],
            "created_at": moment,
            "updated_at": moment,
        }
        with self._lock:
            data = self.load()
            if any(self.hash_of(existing) == self.hash_of(row) for existing in data["clients"]):
                raise AdminError("that licence key is already in the list")
            data["clients"].append(row)
            self.save(data)
        return row

    def update(self, license_key: Any, **fields: Any) -> Dict[str, Any]:
        """Edit one row.  ``pc_id`` / ``expiry`` / ``status`` are validated."""
        row = self._require(license_key)
        patch: Dict[str, Any] = {}
        if "customer" in fields:
            name = " ".join(str(fields.get("customer") or "").split())
            if not name:
                raise AdminError("the customer's name cannot be empty")
            patch["customer"] = name
        if "pc_id" in fields:
            patch["pc_id"] = self.check_pc_id(fields.get("pc_id"))
        if "expiry" in fields:
            try:
                patch["expiry"] = ledger.normalize_expiry(fields.get("expiry"))
            except ledger.LedgerError as exc:
                raise AdminError(str(exc)) from exc
            if not patch["expiry"]:
                raise AdminError("give an expiry date or 'lifetime'")
        if "status" in fields:
            status = str(fields.get("status") or "").strip().lower()
            if status not in ledger.STATUSES:
                raise AdminError(f"status must be one of: {', '.join(ledger.STATUSES)}")
            patch["status"] = status
        if "notes" in fields:
            patch["notes"] = str(fields.get("notes") or "")
        if not patch:
            return row
        return self._apply(row, **patch)

    def revoke(self, license_key: Any) -> Dict[str, Any]:
        """Stop this key working at the next check (the row stays, signed)."""
        return self._apply(self._require(license_key), status=ledger.STATUS_REVOKED)

    def restore(self, license_key: Any) -> Dict[str, Any]:
        return self._apply(self._require(license_key), status=ledger.STATUS_ACTIVE)

    def rebind(self, license_key: Any, pc_id: Any) -> Dict[str, Any]:
        """Move a licence to another PC (the customer sends the new PC ID)."""
        clean = self.check_pc_id(pc_id)
        if not clean:
            raise AdminError("a PC ID is required to bind the licence")
        return self._apply(self._require(license_key), pc_id=clean)

    def unbind(self, license_key: Any) -> Dict[str, Any]:
        return self._apply(self._require(license_key), pc_id="")

    def extend(self, license_key: Any, days: int) -> Dict[str, Any]:
        """Add ``days`` to the later of today / the current expiry."""
        row = self._require(license_key)
        if ledger.is_lifetime(row.get("expiry")):
            return row
        current = ledger.parse_date(row.get("expiry"))
        today = nettime.today_from()
        start = current if current and current > today else today
        return self._apply(row, expiry=ledger.expiry_from_now(int(days), start))

    def remove(self, license_key: Any) -> None:
        """Delete a row outright (a published copy stops listing it)."""
        row = self._require(license_key)
        with self._lock:
            data = self.load()
            data["clients"] = [
                existing
                for existing in data["clients"]
                if self.hash_of(existing) != self.hash_of(row)
            ]
            self.save(data)

    # -- signing ----------------------------------------------------------
    def private_key(self) -> rsa.PrivateKey:
        """Load ``private.pem`` once (raises :class:`AdminError` when missing)."""
        if self._private is not None:
            return self._private
        if not self.has_private_key:
            raise AdminError(
                f"{self.private_path} is missing - run "
                "py tools\\generate_msguard_keys.py to create the signing key"
            )
        try:
            with open(self.private_path, "r", encoding="utf-8") as handle:
                self._private = rsa.load_private_key(handle.read())
        except Exception as exc:
            raise AdminError(f"the signing key could not be read ({exc})") from exc
        return self._private

    def public_key(self) -> rsa.PublicKey:
        return self.private_key().public

    @property
    def key_id(self) -> str:
        """The ``public_key_id`` a published ledger carries (``""`` if no key)."""
        try:
            return self.public_key().key_id
        except AdminError:
            return ""

    def ledger_rows(self) -> List[ledger.LedgerRow]:
        """The client list as signable rows (key taken from ``clients.json``)."""
        return [
            ledger.LedgerRow(
                license_key=str(row.get("key") or ""),
                pc_id=str(row.get("pc_id") or ""),
                customer=str(row.get("customer") or ""),
                expiry=str(row.get("expiry") or ""),
                status=str(row.get("status") or ledger.STATUS_ACTIVE),
                issued_at=str(row.get("issued_at") or ""),
                notes=str(row.get("notes") or ""),
            )
            for row in self.clients
        ]

    def document(self) -> Dict[str, Any]:
        """Sign every row and the whole list; the shippable ``dict``."""
        return ledger.build_document(self.private_key(), self.ledger_rows())

    def ledger_text(self) -> str:
        """What gets committed to the repository (``licenses.json``)."""
        return ledger.dumps(self.document())

    def export(self, path: str) -> str:
        """Write the signed list to ``path`` (the *Export* button)."""
        text = self.ledger_text()
        folder = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(folder, exist_ok=True)
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temporary, path)
        return path

    def verify_text(self, text: str) -> Dict[str, Any]:
        """Self-check a signed list: document signature, then every row."""
        try:
            public_key = self.public_key()
        except AdminError as exc:
            return {"ok": False, "error": str(exc)}
        try:
            document = ledger.loads(text)
        except ledger.LedgerError as exc:
            return {"ok": False, "error": str(exc)}
        ok, why = ledger.verify_document(public_key, document)
        if not ok:
            return {"ok": False, "error": f"document: {why}"}
        rows = document.get("rows") or []
        by_hash = {self.hash_of(row): str(row.get("key") or "") for row in self.clients}
        broken: List[str] = []
        for row in rows:
            license_key = by_hash.get(str(row.get("key_hash") or ""), "")
            if not license_key:
                broken.append("a row is not in clients.json")
                continue
            row_ok, row_why = ledger.verify_row(public_key, row, license_key)
            if not row_ok:
                broken.append(row_why)
        if broken:
            return {"ok": False, "error": f"row: {broken[0]}", "rows": len(rows)}
        return {"ok": True, "rows": len(rows), "key_id": public_key.key_id}

    # -- git settings / publishing ----------------------------------------
    @property
    def git_config_path(self) -> str:
        """``admin_keymaker/git.json`` - repo + token (git-ignored, local only)."""
        return os.path.join(self.folder, "git.json")

    def load_git_config(self) -> Dict[str, str]:
        """Repository settings; the token may also come from ``MSG_GITHUB_TOKEN``."""
        from msguard import gitapi

        data: Dict[str, Any] = {}
        try:
            with open(self.git_config_path, "r", encoding="utf-8") as handle:
                data = json.load(handle) or {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        return {
            "repo": str(data.get("repo") or gitapi.DEFAULT_REPO),
            "branch": str(data.get("branch") or gitapi.DEFAULT_BRANCH),
            "path": str(data.get("path") or gitapi.DEFAULT_LEDGER_PATH),
            "token": str(data.get("token") or os.environ.get("MSG_GITHUB_TOKEN") or ""),
            # The live licence database the customers read; ``publish`` writes
            # here first, then mirrors to the repository.
            "gist_id": str(data.get("gist_id") or ""),
            "gist_file": str(data.get("gist_file") or ""),
        }

    def save_git_config(self, **fields: Any) -> Dict[str, str]:
        current = self.load_git_config()
        current.update({key: str(value or "") for key, value in fields.items() if key in current})
        with open(self.git_config_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(current, handle, indent=2)
            handle.write("\n")
        return current

    def publish(self, **overrides: Any) -> Dict[str, Any]:
        """Sign, self-check, then publish ``licenses.json``.

        Two destinations, in this order:

        1. the seller's **secret Gist** - what every shipped customer actually
           reads (``client_guard.verifier`` only ever fetches the Gist id from
           ``client_guard.pubkey``).  Publishing only to the repository left
           every customer on the old ledger, so revocations silently never
           landed.  The Gist write needs the seller's PAT
           (``MSG_GITHUB_TOKEN`` or the ``token`` field of ``git.json``).
        2. the GitHub **repository** file, kept as the human-readable mirror.

        A Gist failure is reported but does not block the repository mirror:
        the seller sees exactly which destination failed.
        """
        from msguard import gitapi

        settings = self.load_git_config()
        settings.update({key: str(value) for key, value in overrides.items() if value is not None})
        try:
            text = self.ledger_text()
        except AdminError as exc:
            return {"ok": False, "error": str(exc)}
        check = self.verify_text(text)
        if not check.get("ok"):
            return {
                "ok": False,
                "error": f"refusing to publish an invalid list - {check.get('error')}",
            }

        results: Dict[str, Any] = {}
        # 1. The Gist: the live licence database the customers read.
        from msguard import gist as gistapi_mod

        gist_id = str(settings.get("gist_id") or gistapi_mod.DEFAULT_GIST_ID)
        gist_result = gistapi_mod.write_gist(
            text,
            gist_id=gist_id,
            file_name=str(settings.get("gist_file") or gistapi_mod.GIST_FILE),
            token=str(settings.get("token") or ""),
        )
        results["gist"] = gist_result
        if not gist_result.get("ok"):
            return {
                "ok": False,
                "error": (
                    "the licence Gist was not updated - customers would keep "
                    "the old list. " + str(gist_result.get("error"))
                ),
                "gist": gist_result,
            }

        # 2. The repository mirror (best effort: a mirror failure must not
        #    hide the fact that the Gist - the source customers read - is fresh).
        repo_result = gitapi.publish_ledger(
            settings["repo"],
            text,
            token=settings["token"],
            branch=settings["branch"],
            path=settings["path"],
        )
        results["repo"] = repo_result
        result: Dict[str, Any] = {
            "ok": bool(repo_result.get("ok")) or True,
            "rows": check.get("rows"),
            "gist": gist_result,
            "repo": repo_result,
            "commit": repo_result.get("commit"),
        }
        if not repo_result.get("ok"):
            result["warning"] = (
                "the Gist is updated (customers see the change) but the "
                "repository mirror failed: " + str(repo_result.get("error"))
            )
        return result
