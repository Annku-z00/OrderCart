"""
licence/store.py
================

Local activation state: the signed licence record, the bound device id and the
last online answer, in ``state/licence.json``.

Design notes
------------
* **The record is the seller's signed document, stored verbatim.**  Nothing
  here re-signs or rewrites it, so a local edit cannot produce a valid
  licence: :mod:`licence.verifier` checks the Ed25519 signature on every start
  anyway.  The file is a cache, not a trust anchor.
* **Writes are atomic** (``.tmp`` + ``os.replace``) so a crash or a power cut
  during activation cannot leave a half-written licence.
* **No plain key is persisted beyond the signed record** — the record itself
  carries it, which is what lets the app re-show the expiry and the hint on the
  next launch.  The file lives in the customer's own state folder.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, Optional

LICENCE_FILE = "licence.json"

#: The statuses a cached online answer may carry.
ONLINE_OK = "active"
ONLINE_REVOKED = "revoked"
ONLINE_EXPIRED = "expired"
ONLINE_UNKNOWN = "unknown"


class LicenceStore:
    """Read/write ``state/licence.json`` — a thin, thread-safe JSON file."""

    def __init__(self, state_dir: str) -> None:
        self._path = os.path.join(state_dir, LICENCE_FILE)
        self._lock = threading.Lock()
        os.makedirs(state_dir, exist_ok=True)

    @property
    def path(self) -> str:
        return self._path

    # -- raw io ---------------------------------------------------------
    def load(self) -> Dict[str, Any]:
        """The stored activation (``{}`` when there is none / it is unreadable)."""
        with self._lock:
            return self._load_unlocked()

    def _load_unlocked(self) -> Dict[str, Any]:
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {}
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _write_unlocked(self, data: Dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp, self._path)

    # -- activation -----------------------------------------------------
    def activate(self, record: Dict[str, Any], device_id: str) -> Dict[str, Any]:
        """Store a freshly activated licence record.

        The cached online answer belongs to the record it was learned for.  An
        activation that *replaces* that record drops every key of the old
        answer with it - including the ``"lifetime"`` sentinel and any
        remembered extension in ``online_expires_at``.  Carrying a lifetime
        grant over to a new, dated licence would let it run offline forever.

        Re-applying the **same** signed record (the customer pastes the file
        they already activated, perhaps while offline) is not a replacement:
        the answer that record earned is kept, so an extension or a
        ``"lifetime"`` grant the ledger already confirmed is not thrown away
        and the licence cannot fall into a false lockout.  A missing or
        malformed previous record counts as changed.
        """
        with self._lock:
            data = self._load_unlocked()
            previous = data.get("record")
            same_record = (
                isinstance(previous, dict)
                and isinstance(record, dict)
                and previous == record
            )
            data["v"] = 1
            data["record"] = record
            data["device_id"] = device_id
            data["activated_at"] = data.get("activated_at") or _now()
            # A successful activation always clears a stale revocation.
            data.pop("revoked", None)
            if not same_record:
                for key in (
                    "online_status",
                    "online_detail",
                    "online_checked_at",
                    "online_expires_at",
                    "verified_online",
                ):
                    data.pop(key, None)
            self._write_unlocked(data)
            return data

    def record(self) -> Optional[Dict[str, Any]]:
        """The stored signed record, or ``None``."""
        value = self.load().get("record")
        return value if isinstance(value, dict) else None

    def bound_device(self) -> str:
        """The device id the licence was activated on ("" when unknown)."""
        return str(self.load().get("device_id") or "")

    def clear(self) -> None:
        """Forget the activation (used by *Deactivate on this PC*)."""
        with self._lock:
            try:
                os.remove(self._path)
            except FileNotFoundError:
                pass
            except Exception:
                pass

    # -- cached online answer -------------------------------------------
    def set_online(self, status: str, detail: str = "", expires_at: str = "") -> None:
        """Remember the last ledger answer so the UI can show it quietly.

        ``expires_at`` is the *effective* term the ledger just confirmed.  On
        ``ONLINE_OK`` it is always written: a blank term is stored as the
        literal sentinel ``"lifetime"`` (a lifetime grant has no expiry), so an
        offline start can keep a licence the seller extended - or made
        lifetime - online running past the date baked into the signed file, and
        a stale earlier extension never wrongly caps it.

        The ``revoked`` marker is only *set* by ``ONLINE_REVOKED`` and only
        *cleared* by ``ONLINE_OK``.  Every other answer (``expired`` /
        ``unknown``) leaves it untouched: a revoked licence whose ledger row
        later reports ``expired`` must not lose its local revocation, or the
        offline gate would grant grace again.
        """
        with self._lock:
            data = self._load_unlocked()
            if not data:
                return
            data["online_status"] = status
            data["online_detail"] = detail
            data["online_checked_at"] = _now()
            if status == ONLINE_OK:
                # Always overwrite: the just-confirmed term (or "lifetime")
                # replaces any term a previous answer remembered.
                data["online_expires_at"] = str(expires_at).strip() or "lifetime"
                data.pop("revoked", None)
            else:
                if str(expires_at or "").strip():
                    data["online_expires_at"] = str(expires_at).strip()
                if status == ONLINE_REVOKED:
                    data["revoked"] = True
                # Any other status (expired / unknown) leaves ``revoked`` as-is.
            try:
                self._write_unlocked(data)
            except Exception:
                pass

    def online_status(self) -> str:
        return str(self.load().get("online_status") or "")

    def online_detail(self) -> str:
        return str(self.load().get("online_detail") or "")

    def online_checked_at(self) -> str:
        return str(self.load().get("online_checked_at") or "")

    def online_expires_at(self) -> str:
        """The expiry the last online answer confirmed.

        ``""`` when nothing is known, the literal ``"lifetime"`` when the last
        ``ONLINE_OK`` answer confirmed a lifetime grant (no expiry).
        """
        return str(self.load().get("online_expires_at") or "")

    def is_revoked_locally(self) -> bool:
        """True when the last successful online check said *revoked*."""
        return bool(self.load().get("revoked"))


def _now() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
