"""
client_guard/store.py
=====================

The activation record on the customer's PC: ``state/guard.bin``.

What is stored
--------------
A small JSON document, sealed with :mod:`msguard.secretbox` (DPAPI on Windows,
a PBKDF2 + HMAC box keyed from ``PC_ID`` elsewhere)::

    {"key": "MSH-…", "pc_id": "<64 hex>", "row": {...}, "document_sha": "…",
     "activated_at": "…", "last_seen": "…", "last_check": "…",
     "online_status": "active", "warned_hwid": "…"}

``row`` is the **signed ledger row verbatim** - nothing here re-signs it, and
:mod:`client_guard.verifier` re-checks the signature on every start.  The file
is therefore a cache of proof, never a trust anchor: editing it is as useful as
editing a checksum.

Why sealed
----------
A plain JSON file could be copied from a licensed PC to an unlicensed one, and
its ``expiry`` / ``status`` fields edited with Notepad.  DPAPI binds the blob to
the Windows user *and* machine (``CRYPTPROTECT_LOCAL_MACHINE`` plus the UI
flag, so no prompt ever appears); the portable fallback keys from ``PC_ID`` so
a copied file refuses to open (``"does not belong to this PC"``).

Writes are atomic and durable (``.tmp`` + ``flush`` + ``fsync`` +
``os.replace``) - a power cut during activation must not leave a half-written
record that locks a paying customer out.  A record that cannot be opened, or
that carries a schema this build cannot read, is reported through
:attr:`GuardStore.problem` so the verifier can re-check it against the signed
ledger before calling the customer "damaged"; ``load()`` itself keeps its old
contract of ``{}`` for anything unusable.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, Optional

from msguard import secretbox

#: The sealed file name inside the app's ``state/`` folder.
GUARD_FILE = "guard.bin"

#: Extra DPAPI binding: a blob is only useful to this feature, this version.
ENTROPY = b"msguard/activation/v1"

#: The only version this module writes.
RECORD_VERSION = 1

#: Fields the verifier reads directly.  A seal missing one of them came from a
#: different build (or a partial write) and must be re-verified, not trusted.
#: ``source`` is deliberately optional: an older *normal* activation has a
#: valid key and row but no provenance field, and must still work offline.
REQUIRED_FIELDS = ("key", "pc_id", "row", "activated_at", "last_seen",
                   "last_check", "online_status")

#: Load problems the verifier can act on.  ``""`` means a clean record.
PROBLEM_MISSING = "missing"
PROBLEM_UNREADABLE = "unreadable"
PROBLEM_BAD_SCHEMA = "bad_schema"
PROBLEM_NEWER_VERSION = "newer_version"
PROBLEM_OTHER_PC = "other_pc"


class GuardStore:
    """Thread-safe, sealed read/write of the activation record."""

    def __init__(self, state_dir: str, pc_id: str = "") -> None:
        self._path = os.path.join(str(state_dir or "state"), GUARD_FILE)
        self._pc_id = str(pc_id or "")
        self._lock = threading.Lock()
        self._load_problem = ""

    # -- properties ------------------------------------------------------
    @property
    def problem(self) -> str:
        """Why the last :meth:`load` could not return a usable record.

        Kept separate from the returned dict so an old caller still sees ``{}``
        for a damaged seal while the verifier can decide whether the published
        ledger can repair it.
        """
        return self._load_problem

    @property
    def path(self) -> str:
        """Absolute path of the sealed record (for logs and *Deactivate*)."""
        return self._path

    @property
    def exists(self) -> bool:
        return os.path.exists(self._path)

    def set_pc_id(self, pc_id: str) -> None:
        """Tell the store which machine key to seal with (after a probe)."""
        self._pc_id = str(pc_id or "")

    # -- raw io ----------------------------------------------------------
    def load(self) -> Dict[str, Any]:
        """The stored record, or ``{}`` when there is none / it is unreadable."""
        with self._lock:
            return self._load_unlocked()

    @staticmethod
    def _schema_problem(data: Any) -> str:
        """``""`` for a record this build can read, else a problem code."""
        if not isinstance(data, dict) or not data:
            return PROBLEM_BAD_SCHEMA
        try:
            version = int(data.get("v", 0))
        except (TypeError, ValueError):
            return PROBLEM_BAD_SCHEMA
        if version > RECORD_VERSION:
            return PROBLEM_NEWER_VERSION
        if version < 0:
            return PROBLEM_BAD_SCHEMA
        if any(name not in data for name in REQUIRED_FIELDS):
            return PROBLEM_BAD_SCHEMA
        if not isinstance(data.get("pc_id"), str) or not isinstance(data.get("row"), dict):
            return PROBLEM_BAD_SCHEMA
        return ""

    def _load_unlocked(self) -> Dict[str, Any]:
        self._load_problem = ""
        try:
            with open(self._path, "rb") as handle:
                blob = handle.read()
        except FileNotFoundError:
            self._load_problem = PROBLEM_MISSING
            return {}
        except Exception:
            self._load_problem = PROBLEM_UNREADABLE
            return {}
        if not blob:
            self._load_problem = PROBLEM_MISSING
            return {}
        try:
            clear = secretbox.unprotect(
                blob, entropy=ENTROPY, machine_secret=self._pc_id.encode("utf-8")
            )
            data = json.loads(clear.decode("utf-8"))
        except Exception as exc:
            # A record sealed for another PC, or a corrupted file.  Both mean
            # "not activated *here*"; verifier decides whether the signed list
            # can repair it before calling the customer "damaged".
            text = str(exc).lower()
            self._load_problem = (
                PROBLEM_OTHER_PC
                if ("cannot open" in text or "does not belong" in text)
                else PROBLEM_UNREADABLE
            )
            return {}
        problem = self._schema_problem(data)
        if problem:
            # Hand the raw dict back so the verifier can salvage the key / row
            # for a re-verification against the signed list.  ``problem`` says
            # this is *not* a record to trust as-is.
            self._load_problem = problem
            return data if isinstance(data, dict) else {}
        return data

    def save(self, data: Dict[str, Any]) -> bool:
        """Seal and atomically replace the record; ``False`` when it failed."""
        with self._lock:
            return self._write_unlocked(data)

    def _write_unlocked(self, data: Dict[str, Any]) -> bool:
        payload = dict(data or {})
        payload["v"] = RECORD_VERSION
        try:
            blob = secretbox.protect(
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                entropy=ENTROPY,
                machine_secret=self._pc_id.encode("utf-8"),
            )
        except Exception:
            return False
        temporary = self._path + ".tmp"
        try:
            folder = os.path.dirname(self._path) or "."
            os.makedirs(folder, exist_ok=True)
            with open(temporary, "wb") as handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            # The old file stays intact until the new bytes are on disk, so an
            # interrupted save can only leave a stale record - never a torn one.
            os.replace(temporary, self._path)
        except Exception:
            try:
                os.remove(temporary)
            except Exception:
                pass
            return False
        return True

    def clear(self) -> None:
        """Forget this PC's activation (*Deactivate* / a refused record)."""
        with self._lock:
            for name in (self._path, self._path + ".tmp"):
                try:
                    os.remove(name)
                except FileNotFoundError:
                    continue
                except Exception:
                    continue

    # -- field helpers ---------------------------------------------------
    def update(self, **fields: Any) -> bool:
        """Merge ``fields`` into the record and save (no-op when unactivated)."""
        with self._lock:
            data = self._load_unlocked()
            if not data:
                return False
            data.update(fields)
            return self._write_unlocked(data)

    def record(self) -> Optional[Dict[str, Any]]:
        """The sealed record when there is one, else ``None``."""
        data = self.load()
        return data or None

    def key(self) -> str:
        return str(self.load().get("key") or "")

    def pc_id(self) -> str:
        return str(self.load().get("pc_id") or "")

    def row(self) -> Optional[Dict[str, Any]]:
        value = self.load().get("row")
        return value if isinstance(value, dict) else None
