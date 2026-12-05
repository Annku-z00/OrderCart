"""
licence/verifier.py
===================

The one place that decides whether this machine may run: offline signature +
expiry + device binding, then the **online ledger** for revocation.

Two kinds of activation
-----------------------
* **licence file** — the seller sends the signed JSON that
  ``keymaker license <client>`` printed.  That record carries an Ed25519
  signature, so the app can prove the expiry / plan / name offline.  This is
  what works with no internet.
* **licence key only** — the customer types ``OC-XXXX-XXXX-XXXX``.  A short
  key cannot carry a signature, so there is nothing to prove offline: the
  seller's published ledger is the authority, and it is re-checked on every
  start (that is how a revocation reaches the customer).

Order of checks on every start
------------------------------
1. **Signature** — a record with a signature must verify against
   ``LICENCE_PUBLIC_KEY``.  A tampered file stops here.
2. **Expiry** — ``expires_at`` against the local date (``""`` = lifetime).
3. **Device** — the record's ``device_id`` must be this machine.
4. **Ledger (online)** — the key must be listed as ``active`` and not revoked,
   and the entry's ``device_id`` (the machine the seller bound it to with
   ``keymaker bind-device`` / ``add-client --device-id``) must be this machine
   too.  That is the only channel a seller-side binding reaches the customer
   through, so a key-typed activation cannot be repeated on a second PC.

Every result is a small dict with ``ok``, a ``code`` and a human ``reason``,
never an exception.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from datetime import date, datetime
from typing import Any, Callable, Dict, Optional

from . import crypto
from .device import device_id as detect_device_id
from .remote import fetch_document
from .store import (
    ONLINE_EXPIRED,
    ONLINE_OK,
    ONLINE_REVOKED,
    ONLINE_UNKNOWN,
    LicenceStore,
)

#: A successful ledger answer is reused for this long before asking again.
LEDGER_TTL_SECONDS = 6 * 60 * 60

#: The device-id shapes this app itself reports (``licence/device.py``):
#: ``d_<hex>``, and the literal ``unknown`` when the platform probe fails.
#: A ledger value that is neither is seller-side data the app cannot interpret
#: (a hand-typed ``PC-1``, a placeholder from before the binding existed) and
#: is never treated as a mismatch - locking a paying customer out over a value
#: their own machine could not have produced would be worse than not enforcing.
_APP_DEVICE_RE = re.compile(r"^(?:d_[0-9a-fA-F]{8,32}|unknown)$")


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------
def _parse_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except Exception:
        pass
    for fmt in ("%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except Exception:
            continue
    return None


def days_left(expires_at: Any, today: Optional[date] = None) -> Optional[int]:
    """Days until expiry; ``None`` for a lifetime licence."""
    target = _parse_date(expires_at)
    if target is None:
        return None
    return (target - (today or date.today())).days


# ---------------------------------------------------------------------------
# Result helpers
# ---------------------------------------------------------------------------
def _ok(reason: str = "", code: str = "ok", **extra: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "ok": True,
        "code": code,
        "reason": reason,
        # Mirror of ``_fail``: a passing verdict is trusted.  ``activate()``
        # returns this dict straight to the bridge, and the activation screen
        # reads ``trusted`` from it - so leaving it out made a *successful*
        # activation report ``trusted: None``.  ``extra`` can still override.
        "trusted": True,
    }
    result.update(extra)
    return result


def _fail(code: str, reason: str, **extra: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "ok": False,
        "code": code,
        "reason": reason,
        # A failed verdict is never trusted.  ``status()`` reads this key first,
        # so leaving it out (as it used to) meant a caller comparing
        # ``verdict["trusted"]`` saw ``None`` instead of ``False`` for a
        # revoked / expired / mistyped licence.  ``extra`` can still override it.
        "trusted": False,
    }
    result.update(extra)
    return result


def _hint(key: Any) -> str:
    try:
        return crypto.key_hint(str(key or ""))
    except Exception:
        return ""


def _ledger_summary(document: Any, count: int) -> str:
    """``"generated 2026-11-10 11:17 · 1 key"`` for a refusing ledger.

    "not in the seller's list" on its own is unactionable: the seller may have
    issued the key a second earlier (or the download may predate the publish),
    and the customer cannot tell "wrong key" from "list is out of date".  The
    publish stamp and the size of the list that was actually consulted make the
    difference visible in the activation screen and in the log.
    """
    payload = document.get("payload") if isinstance(document, dict) else None
    stamp = str((payload or {}).get("generated_at") or "").strip()
    keys = "1 key" if count == 1 else f"{count} keys"
    if not stamp:
        return keys
    # ``2026-11-10T11:17:32`` -> ``2026-11-10 11:17``; minute precision is
    # enough to separate "published after this download" from "never published".
    return f"generated {stamp.replace('T', ' ')[:16]} \u00b7 {keys}"


def _bound_elsewhere(device: str) -> str:
    """The refusal text for a key the seller bound to another machine.

    Names both sides of the mismatch in a way the customer can act on: the app
    shows their own device id (Settings -> *Copy device id*), and the seller's
    ``keymaker bind-device`` / ``reset-device`` is the fix.
    """
    return (
        f"this licence key is bound to another PC ({device}) - send the seller "
        "this PC's device id (Settings -> Copy device id) or ask for a device "
        "reset"
    )


# ---------------------------------------------------------------------------
# The verifier
# ---------------------------------------------------------------------------
class LicenceVerifier:
    """Owns the local store plus the two trust inputs (public key, ledger)."""

    def __init__(
        self,
        state_dir: str,
        public_key: str,
        ledger_url: str = "",
        *,
        require_online: bool = False,
        offline_grace_days: int = 7,
        ledger_ttl_seconds: int = LEDGER_TTL_SECONDS,
        fetch: Optional[Callable[..., Any]] = None,
        clock: Optional[Callable[[], date]] = None,
        device: Optional[Callable[[], str]] = None,
    ) -> None:
        self.store = LicenceStore(state_dir)
        self._state_dir = state_dir
        self.public_key_text = (public_key or "").strip()
        self._public = crypto.decode_public_key(self.public_key_text)
        self.ledger_url = (ledger_url or "").strip()
        self.require_online = bool(require_online)
        self.offline_grace_days = max(0, int(offline_grace_days))
        self.ledger_ttl_seconds = max(0, int(ledger_ttl_seconds))
        self._fetch = fetch
        self._clock = clock
        self._device = device
        #: ``(monotonic_stamp, entries)`` of the last accepted ledger.
        self._ledger_cache: Any = (0.0, {})

    # -- small accessors -------------------------------------------------
    @property
    def public_key_configured(self) -> bool:
        """False while ``LICENCE_PUBLIC_KEY`` is still empty/unreadable."""
        return self._public is not None

    @property
    def key_fingerprint(self) -> str:
        """Short fingerprint of the embedded public key (KeyMaker's key id)."""
        if not self._public:
            return ""
        return hashlib.sha256(self._public).hexdigest()[:16]

    def _today(self) -> date:
        return self._clock() if callable(self._clock) else date.today()

    def local_device_id(self) -> str:
        if callable(self._device):
            return str(self._device())
        return detect_device_id(self._state_dir)

    def _foreign_device(self, bound: Any) -> str:
        """The seller's binding when it names a machine that is **not** this one.

        ``""`` (the common answer) means "the key may still be claimed here":

        * an empty binding is a licence the seller has not bound yet - the
          first PC to activate it claims it, exactly as before;
        * an unknowable local id (a VM without a ``MachineGuid``, a broken
          platform probe) must never lock a paying customer out of their own
          machine, so it is treated as a match;
        * a value the app could not have produced (``PC-1`` typed into
          ``clients.json`` by hand, a pre-binding placeholder) cannot be
          compared with anything, so it is treated as a match too.

        Anything else is a genuine mismatch and gets refused - that is what
        makes one licence key one PC.
        """
        value = str(bound or "").strip()
        if not value:
            return ""
        mine = self.local_device_id()
        if not mine or mine == value:
            return ""
        if not (_APP_DEVICE_RE.match(value) and _APP_DEVICE_RE.match(mine)):
            return ""
        return value

    # -- status ----------------------------------------------------------
    def status(self, check_online: bool = True) -> Dict[str, Any]:
        """Everything the activation screen / Settings card needs."""
        data = self.store.load()
        record = data.get("record") if isinstance(data.get("record"), dict) else None
        result: Dict[str, Any] = {
            "activated": bool(record),
            "trusted": False,
            "code": "not_activated",
            "reason": "no licence is activated on this PC",
            "configured": self.public_key_configured,
            "key_fingerprint": self.key_fingerprint,
            "device_id": self.local_device_id(),
            "require_online": self.require_online,
            "online": self.store.online_status() or ONLINE_UNKNOWN,
            "online_detail": self.store.online_detail(),
            "online_checked_at": self.store.online_checked_at(),
            "name": "",
            "plan": "",
            "key_hint": "",
            "issued_at": "",
            "expires_at": "",
            "lifetime": False,
            "days_left": None,
            "activated_at": "",
        }
        if not self.public_key_configured:
            # A build that has not embedded ``LICENCE_PUBLIC_KEY`` yet (a dev
            # checkout, or a release published before the key was pasted in)
            # would otherwise lock itself out: no record can ever be trusted,
            # and any key typed would be rejected as a bad ledger.  Stay
            # honest about it — warn, and let the app open.
            result["trusted"] = True
            result["code"] = "unconfigured"
            result["reason"] = (
                "this build has no licence public key yet, so licensing is "
                "not enforced"
            )
            result["warn"] = True
            return result

        if not record:
            return result

        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        expires_at = str(payload.get("expires_at") or "")
        result.update(
            {
                "name": str(payload.get("name") or ""),
                "plan": str(payload.get("plan") or ""),
                "key_hint": _hint(payload.get("key")),
                "issued_at": str(payload.get("issued_at") or ""),
                "expires_at": expires_at,
                "lifetime": not expires_at.strip(),
                "days_left": days_left(expires_at, self._today()),
                "activated_at": str(data.get("activated_at") or ""),
                "verified_online": bool(data.get("verified_online")),
            }
        )

        verdict = (
            self.verify_stored()
            if check_online
            else self._apply_offline_grace(record, self._verify_offline(record))
        )
        result["trusted"] = bool(verdict.get("ok"))
        result["code"] = str(verdict.get("code") or "")
        result["reason"] = str(verdict.get("reason") or "")
        for key in ("online", "warn"):
            if key in verdict:
                result[key] = verdict[key]
        return result

    # -- the gate --------------------------------------------------------
    def verify_stored(self) -> Dict[str, Any]:
        """Verify the stored activation, including the online ledger check."""
        record = self.store.record()
        if not record:
            return _fail("not_activated", "no licence is activated on this PC")
        offline = self._verify_offline(record)
        if not offline["ok"]:
            return offline
        if offline.get("code") == "unconfigured":
            return offline  # nothing to trust yet; stay honest, stay usable
        return self._check_ledger(record)

    def _verify_offline(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Steps 1-3: signature, expiry, device binding."""
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        signature = str(record.get("signature") or "")

        if not self.public_key_configured:
            return _ok(
                "this build has no licence public key yet, so the licence "
                "cannot be verified",
                code="unconfigured",
                warn=True,
            )

        if signature:
            ok, reason = crypto.verify_license(self._public, record)
            if not ok:
                return _fail("invalid_signature", f"the licence is not valid: {reason}")
        else:
            # Activated with a key only: prove it against the ledger instead.
            if not str(payload.get("key") or ""):
                return _fail("invalid_record", "the stored licence has no usable data")

        expires_at = str(payload.get("expires_at") or "")
        if expires_at:
            target = _parse_date(expires_at)
            if target is None:
                return _fail("bad_expiry", f"licence expiry {expires_at!r} is unreadable")
            if target < self._today():
                # The term ran out.  That is final *online* (the ledger decides),
                # but offline the seller may have extended the key and the app
                # cannot see it — ``offline_grace_days`` covers exactly that
                # window.  So do not fail here; let the ledger take the call.
                # ``_check_ledger`` still refuses an expired entry when the
                # ledger is reachable, and ``_offline_policy`` refuses once the
                # grace window is blown.
                return _ok(
                    f"licence expired on {expires_at} - the online check decides",
                    code="expired_grace",
                    warn=True,
                    expires_at=expires_at,
                )

        # 3. Device binding: the same rule as the ledger check, so a record and
        # the ledger can never disagree about what counts as "another PC".
        foreign = self._foreign_device(payload.get("device_id"))
        if foreign:
            return _fail("wrong_device", _bound_elsewhere(foreign))
        return _ok("licence signature and term are valid", code="valid")

    # -- offline grace ---------------------------------------------------
    def _local_expiry(self, record: Dict[str, Any]) -> Optional[date]:
        """The latest term this PC can prove without asking the ledger.

        The signed file is the seller's statement, but an online check can
        learn a **later** term (the seller extended the key) - or that the key
        is now a **lifetime** grant - and remember it in ``online_expires_at``.
        Offline, the licence may run to whichever of the two is later - never
        past it.  An empty signed expiry is a lifetime file, and the stored
        ``"lifetime"`` sentinel (a lifetime grant confirmed online) both mean
        "nothing expires".
        """
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        expires_at = str(payload.get("expires_at") or "")
        stored = str(self.store.online_expires_at() or "").strip()
        if not expires_at.strip() or stored.lower() == "lifetime":
            return None  # lifetime: nothing to expire
        signed = _parse_date(expires_at)
        online = _parse_date(stored)
        if signed is None:
            return online
        if online is not None and online > signed:
            return online
        return signed

    def _apply_offline_grace(
        self, record: Dict[str, Any], verdict: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Stop an offline licence once ``offline_grace_days`` runs out.

        ``_verify_offline`` only says *the signed term is past* - the seller
        may have extended the key and the app cannot see it while offline, so
        it does not refuse on its own.  This is the hard stop: for
        ``offline_grace_days`` after the latest term this PC can prove, the app
        keeps running with a warning; past that it refuses and tells the
        customer to reconnect once.
        """
        if verdict.get("code") != "expired_grace":
            return verdict
        local = self._local_expiry(record)
        if local is None:
            return verdict
        left = (local - self._today()).days
        if left < -self.offline_grace_days:
            return _fail(
                "expired",
                f"licence expired {-left} days ago - connect once to check it online",
            )
        return verdict

    # -- step 4: the online ledger ---------------------------------------
    def _check_ledger(
        self, record: Dict[str, Any], *, persist_online: bool = True
    ) -> Dict[str, Any]:
        """Ask the published ledger whether this key may still run."""
        payload = record.get("payload") or {}
        try:
            digest = crypto.hash_key(str(payload.get("key") or ""))
        except Exception:
            return _fail("invalid_key", "the licence key in the record is malformed")

        cached = self._cached_entries()
        if cached:
            verdict = self._judge(cached, digest, record, persist_online=persist_online)
            if verdict is not None:
                return verdict

        fetched = fetch_document(self.ledger_url or None, fetch=self._fetch)
        if not fetched.get("ok"):
            return self._offline_policy(
                record,
                str(fetched.get("error") or "offline"),
                bool(fetched.get("offline")),
            )

        ok, reason, entries = crypto.verify_ledger(self._public, fetched.get("document"))
        if not ok:
            return self._offline_policy(
                record,
                f"the online licence list is not trustworthy ({reason})",
                False,
            )

        self._ledger_cache = (time.time(), entries)
        verdict = self._judge(entries, digest, record, persist_online=persist_online)
        if verdict is None:
            verdict = _fail(
                "not_listed",
                "this licence key is not in the seller's list (the published "
                f"list was {_ledger_summary(fetched.get('document'), len(entries))})"
                " - it may have been reissued or removed",
            )
        return verdict

    def _judge(
        self,
        entries: Dict[str, Dict[str, Any]],
        digest: str,
        record: Optional[Dict[str, Any]] = None,
        *,
        persist_online: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Turn one ledger entry into a verdict (``None`` = no such key).

        ``record`` is the licence the caller is judging (the stored one on a
        start, the candidate on an activation).  Reading it from the argument -
        never from ``self.store.record()`` - is what lets activation judge the
        file the customer just supplied *before* anything is written to disk.

        ``persist_online=False`` means "answer only, do not touch
        ``licence.json``": activation uses it so a refusal leaves the stored
        state byte-identical (a revoked cache must survive a failed retry).
        """
        entry = entries.get(digest)
        if not entry:
            return None
        if record is None:
            record = self.store.record()
        status = str(entry.get("status") or "").strip().lower()

        if status == "revoked":
            if persist_online:
                self.store.set_online(ONLINE_REVOKED, "revoked by the seller")
            return _fail(
                "revoked", "this licence was revoked by the seller", online="revoked"
            )

        ledger_expiry = str(entry.get("expires_at") or "")
        if status == "expired":
            if persist_online:
                self.store.set_online(ONLINE_EXPIRED, "expired", ledger_expiry)
            return _fail(
                "expired",
                f"licence expired on {ledger_expiry or '?'}",
                online="expired",
            )

        # The seller binds a licence to one machine (``keymaker bind-device``)
        # and the published ledger is the only channel that binding can reach
        # this PC through.  Without this check one short key activated on every
        # PC that typed it, and ``reset-device`` did nothing until the customer
        # happened to run on the same machine again.
        foreign = self._foreign_device(entry.get("device_id"))
        if foreign:
            return _fail("wrong_device", _bound_elsewhere(foreign))

        payload = record.get("payload") if isinstance(record, dict) else None
        signed_expiry = str((payload or {}).get("expires_at") or "")
        ledger_date = _parse_date(ledger_expiry)
        signed_date = _parse_date(signed_expiry)
        plan = str(entry.get("plan") or "").strip().lower()

        # Effective expiry: whichever the seller granted lasts longer.
        # * ``""`` signed expiry (or a lifetime ledger row) = lifetime;
        # * both dates readable = the later one (a stale ledger never shortens
        #   a term the seller signed longer, and a ledger extension never
        #   contradicts a shorter signed file);
        # * one date unreadable / missing = the other, never a crash.
        if not signed_expiry.strip() or plan == "lifetime":
            effective: Optional[date] = None
        elif signed_date is None:
            effective = ledger_date
        elif ledger_date is not None:
            effective = max(signed_date, ledger_date)
        else:
            effective = signed_date

        if effective is not None and effective < self._today():
            if persist_online:
                self.store.set_online(ONLINE_EXPIRED, "expired", str(effective))
            return _fail(
                "expired",
                f"licence expired on {effective.isoformat()}",
                online="expired",
            )

        if persist_online:
            self.store.set_online(ONLINE_OK, "checked online", str(effective or ""))
        reason = "licence is valid and active online"
        if ledger_date and signed_date and ledger_date < signed_date:
            reason = "licence is valid (local term is newer)"
        return _ok(reason, online="active", expires_at=str(effective or ""))

    def _cached_entries(self) -> Dict[str, Dict[str, Any]]:
        """The last ledger, while it is still fresh enough to reuse."""
        if self.ledger_ttl_seconds <= 0:
            return {}
        stamp, entries = self._ledger_cache
        if not entries or (time.time() - stamp) > self.ledger_ttl_seconds:
            return {}
        return entries

    def _offline_policy(
        self, record: Dict[str, Any], error: str, offline: bool
    ) -> Dict[str, Any]:
        """What to do when the ledger cannot be read.

        * ``require_online`` on -> fail; the seller wants an airtight cut-off.
        * **already answered "revoked" once** -> fail.  ``_judge`` remembers
          that verdict in ``state/licence.json``; without this check a signed
          record could dodge a revocation by simply *pulling the network cable*
          and waiting out the grace window in ``offline_ok`` - a revocation has
          to be permanent until the seller restores the licence.
        * **key-only activation** -> fail.  The short key carries no signature,
          so the published ledger is the *only* thing tying it to the seller.
          With the ledger out of reach there is nothing left to trust, and
          granting grace would let a **revoked** key keep running for
          ``offline_grace_days`` - exactly the hole a revocation must not have.
          Reconnecting is the fix, and the reason says so.
        * far past the expiry, beyond ``offline_grace_days`` -> fail.
        * otherwise -> run, with a visible warning.  A signed, unexpired record
          is still the seller's own statement and the expiry is the hard stop.
        """
        if self.require_online:
            return _fail(
                "offline_required",
                "this licence must be checked online before OrderCart can run "
                f"({error})",
                online="unknown",
            )
        # Revocation is remembered on disk, so losing the connection must not
        # undo it.  ``restore`` + one reachable check clears the flag again.
        try:
            revoked_before = self.store.is_revoked_locally()
        except Exception:
            revoked_before = False
        if revoked_before:
            return _fail(
                "revoked",
                "this licence was revoked by the seller, and the online check "
                f"that could lift it is unavailable ({error})",
                online=ONLINE_REVOKED,
            )
        if not str(record.get("signature") or "").strip():
            return _fail(
                "offline_unverified",
                "this PC was activated with a licence key, so the seller's "
                f"licence list has to be reachable on every start ({error})",
                online=ONLINE_UNKNOWN,
            )
        # The hard stop follows the latest term this PC can prove - the signed
        # file or a later extension / lifetime grant the last online check
        # remembered - so an online ``status()`` falling back offline agrees
        # with ``status(check_online=False)`` for the same record.
        local = self._local_expiry(record)
        left = (local - self._today()).days if local is not None else None
        if left is not None and left < -self.offline_grace_days:
            return _fail(
                "expired",
                f"licence expired {-left} days ago and the online check is "
                "unavailable",
                online=ONLINE_UNKNOWN,
            )
        return _ok(f"offline - {error}", code="offline_ok", online=ONLINE_UNKNOWN,
                   warn=True)

    # -- activation ------------------------------------------------------
    def activate(self, key: str, record: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Activate this PC with a licence key and/or a signed licence file."""
        try:
            canonical = crypto.normalize_key(key)
        except ValueError as exc:
            return _fail("invalid_key", str(exc))

        mine = self.local_device_id()
        if record:
            return self._activate_with_record(canonical, record, mine)
        return self._activate_with_key(canonical, mine)

    def _activate_with_record(
        self, canonical: str, record: Dict[str, Any], mine: str
    ) -> Dict[str, Any]:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if str(payload.get("key") or "") != canonical:
            return _fail(
                "key_mismatch", "that licence file belongs to a different key"
            )
        ok, reason = crypto.verify_license(self._public, record)
        if not ok:
            return _fail("invalid_signature", f"that licence file is not valid: {reason}")

        expires_at = str(payload.get("expires_at") or "")
        target = _parse_date(expires_at)
        if expires_at and (target is None or target < self._today()):
            return _fail(
                "bad_expiry",
                f"that licence has an unreadable expiry date ({expires_at})",
            ) if target is None else _fail("expired", f"that licence expired on {expires_at}")

        # Same rule as ``_foreign_device`` (a value the app could not have
        # produced is never a mismatch), so a file and the ledger agree.
        foreign = self._foreign_device(payload.get("device_id"))
        if foreign:
            return _fail(
                "wrong_device",
                "that licence file is bound to another PC - ask the seller for "
                "a device reset",
            )

        # Judge the candidate record FIRST, without touching ``licence.json``:
        # a refusal must leave the stored state byte-identical (a revoked cache
        # survives a failed retry, and a mistyped / reissued file never claims
        # the machine).  Only a passing verdict may write.
        verdict = self._check_ledger(record, persist_online=False)
        if not verdict.get("ok"):
            return verdict

        self.store.activate(record, mine)
        if verdict.get("online") == ONLINE_OK:
            self.store.set_online(
                ONLINE_OK, "checked online", str(verdict.get("expires_at") or "")
            )
            self._mark_online_verified()
        return _ok("licence activated on this PC", **self._facts())

    def _activate_with_key(self, canonical: str, mine: str) -> Dict[str, Any]:
        if not self.ledger_url:
            return _fail(
                "no_ledger",
                "this build cannot check licences online - ask the seller for a "
                "licence file instead",
            )
        fetched = fetch_document(self.ledger_url, fetch=self._fetch)
        if not fetched.get("ok"):
            detail = str(fetched.get("error") or "no answer")
            if fetched.get("offline"):
                return _fail(
                    "offline",
                    "cannot check this licence without internet: " + detail,
                    offline=True,
                )
            return _fail(
                "ledger_unavailable",
                "the seller's licence list cannot be used: " + detail,
                offline=False,
            )
        ok, reason, entries = crypto.verify_ledger(self._public, fetched.get("document"))
        if not ok:
            return _fail("bad_ledger", f"the online licence list is not valid: {reason}")

        entry = entries.get(crypto.hash_key(canonical))
        if not entry:
            return _fail(
                "not_listed",
                "that licence key is not in the seller's list (the published "
                f"list was {_ledger_summary(fetched.get('document'), len(entries))}); "
                "if the seller has just issued it, press Check again in a minute",
            )
        if str(entry.get("status") or "").lower() == "revoked":
            self.store.set_online(ONLINE_REVOKED, "revoked by the seller")
            return _fail("revoked", "that licence was revoked by the seller")

        expires_at = str(entry.get("expires_at") or "")
        target = _parse_date(expires_at)
        if expires_at and (target is None or target < self._today()):
            self.store.set_online(ONLINE_EXPIRED, "expired")
            return _fail("expired", f"that licence expired on {expires_at}")

        # One key, one PC: the ledger's binding is the authority, and it is the
        # only place a seller-side ``bind-device`` can reach this machine.  An
        # entry without a device id is a licence that has not been bound yet,
        # so the PC that activates it first claims it (same as before).
        bound = str(entry.get("device_id") or "").strip()
        foreign = self._foreign_device(bound)
        if foreign:
            return _fail("wrong_device", _bound_elsewhere(foreign))

        # The ledger is signed, the short key is not: keep the ledger's facts in
        # the same envelope with an empty signature, so every later start knows
        # this activation is proven by the ledger, not by a local signature.
        record = {
            "payload": {
                "v": crypto.LICENSE_VERSION,
                "key": canonical,
                "client_id": str(entry.get("client_id") or ""),
                "name": str(entry.get("name") or ""),
                "plan": str(entry.get("plan") or ""),
                "device_id": bound or mine,
                "issued_at": str(entry.get("issued_at") or ""),
                "expires_at": expires_at,
            },
            "signature": "",
        }
        self.store.activate(record, mine)
        # Record the online term the ledger just confirmed.  ``activate`` cleared
        # the old cached answer; this writes the one that belongs to the record
        # we just stored (a blank term becomes the ``"lifetime"`` sentinel).
        self.store.set_online(ONLINE_OK, "checked online", expires_at)
        self._ledger_cache = (time.time(), entries)
        self._mark_online_verified()
        return _ok("licence activated on this PC", online=ONLINE_OK, **self._facts())

    def refresh_online(self) -> Dict[str, Any]:
        """Re-check the ledger now (the *Check again* button)."""
        self._ledger_cache = (0.0, {})
        record = self.store.record()
        if not record:
            return _fail("not_activated", "no licence is activated on this PC")
        offline = self._verify_offline(record)
        if not offline["ok"]:
            return offline
        return self._check_ledger(record)

    def deactivate(self) -> Dict[str, Any]:
        """Forget this PC's activation (the seller can then rebind)."""
        self.store.clear()
        self._ledger_cache = (0.0, {})
        return _ok("licence removed from this PC")

    # -- helpers ---------------------------------------------------------
    def _mark_online_verified(self) -> None:
        data = self.store.load()
        if not data:
            return
        data["verified_online"] = True
        try:
            self.store._write_unlocked(data)  # noqa: SLF001 - same package
        except Exception:
            pass

    def _facts(self) -> Dict[str, Any]:
        payload = (self.store.record() or {}).get("payload") or {}
        expires_at = str(payload.get("expires_at") or "")
        return {
            "name": str(payload.get("name") or ""),
            "plan": str(payload.get("plan") or ""),
            "key_hint": _hint(payload.get("key")),
            "expires_at": expires_at,
            "days_left": days_left(expires_at, self._today()),
            "device_id": self.local_device_id(),
        }


def verifier_from_config(config: Dict[str, Any], state_dir: str) -> LicenceVerifier:
    """Build a :class:`LicenceVerifier` from the ``licence:`` config block."""
    import licence as licence_pkg  # local import keeps module import cheap

    block = (config or {}).get("licence") or {}
    if not isinstance(block, dict):
        block = {}
    public_key = str(block.get("public_key") or licence_pkg.LICENCE_PUBLIC_KEY or "")
    url = str(block.get("ledger_url") or licence_pkg.LICENCE_LEDGER_URL or "")
    return LicenceVerifier(
        state_dir=os.path.join(state_dir) if state_dir else ".",
        public_key=public_key,
        ledger_url=url,
        require_online=bool(block.get("require_online", False)),
        offline_grace_days=int(block.get("offline_grace_days", 7) or 0),
    )
