"""
client_guard/verifier.py
========================

The one place that decides whether this PC may run the app.

Order of checks (each one is a readable ``code`` in the result)
---------------------------------------------------------------
1. **unlicensed** - no activation record on this PC.
2. **not_configured** - a developer build with no embedded public key: the app
   runs, the result says ``unlocked: True`` and the reason explains why, so a
   missing key can never brick a build in the field.
3. **wrong_device** - the record was sealed for a different ``PC_ID``
   (a copied ``state/`` folder, or a re-imaged machine).  The seller has to
   rebind; nothing on the PC can fix it.
4. **tampered** - the stored row's RSA signature does not verify.
5. **clock_rollback** - the PC's clock is behind a time this machine already
   proved (the classic "set the date back" trick).
6. **revoked** / **expired** - the seller's own answer, from the signed row.
7. **stale** - the last successful online check is older than
   ``OFFLINE_GRACE_DAYS``, so a revocation could not reach this PC any more.

The online ledger check (``check_online=True``) makes the PC fetch
``licenses.json`` from GitHub, verify the **document** signature, find the row
for this key, verify the **row** signature, compare its ``pc_id`` with this
machine and adopt its ``status`` / ``expiry``.  That is how a revocation, a
renewal or a rebind reaches a customer who never gets a new key - and why the
result is re-checked every 30 minutes (``client_guard.monitor``).

Nothing here raises: a licence problem is a normal result, and a network
problem is not a licence problem (it falls back to the last proven row).
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple

from msguard import gitapi, gist as gistapi, keyfmt, ledger, nettime, rsa
from msguard.hwid import PC_ID_DISPLAY_DIGITS

from . import pubkey as pubkey_module
from .store import (
    PROBLEM_MISSING,
    PROBLEM_NEWER_VERSION,
    PROBLEM_OTHER_PC,
    PROBLEM_UNREADABLE,
    GuardStore,
)

#: How long a PC may run on the last proven row without reaching GitHub.
OFFLINE_GRACE_DAYS = 7

#: Marker written by :meth:`Guard.deactivate` so a later start does not
#: silently :meth:`Guard.auto_restore` the licence this PC just forgot.
#: Cleared by a successful :meth:`Guard.activate` or an explicit
#: :meth:`Guard.restore_from_ledger`.
DEACTIVATED_FLAG = "deactivated.flag"

#: The codes a verdict can carry.
CODE_UNLICENSED = "unlicensed"
CODE_NOT_CONFIGURED = "not_configured"
CODE_WRONG_DEVICE = "wrong_device"
CODE_TAMPERED = "tampered"
CODE_ROLLBACK = "clock_rollback"
CODE_REVOKED = "revoked"
CODE_EXPIRED = "expired"
CODE_STALE = "stale"
CODE_OK = "ok"

#: Extra codes used by :meth:`Guard.activate` and the device checks.
CODE_BAD_KEY = "bad_key"
CODE_OFFLINE = "offline"
CODE_BAD_LEDGER = "ledger_invalid"
CODE_NOT_LISTED = "not_listed"
#: The row exists but is not "active" (unpublished / pending / unknown).
CODE_NOT_ACTIVE = "not_active"
CODE_NO_PC = "pc_unknown"

#: The verdicts a *strict* build (:attr:`Guard.purge_on_refusal`) treats as
#: final: the seller's **verified** list said no, or the row's own expiry has
#: run out, so the sealed activation is deleted from disk and the app locks.
#:
#: Deliberately **not** in here: ``offline`` / ``bad_document`` /
#: ``bad_signature`` / ``stale`` / ``clock_rollback`` / ``tampered``.  Those
#: are answers a paying customer can recover from (connect the internet, fix
#: the clock, activate again), and a forged list must never be able to wipe
#: somebody's activation.
PURGE_CODES: Tuple[str, ...] = (
    CODE_REVOKED,
    CODE_EXPIRED,
    CODE_NOT_LISTED,
    CODE_WRONG_DEVICE,
    CODE_NOT_ACTIVE,
)

#: A fetcher returns :func:`msguard.gitapi.read_public_text`'s dict.
Fetcher = Callable[..., Dict[str, Any]]


def _bare(pc_id: Any) -> str:
    """lowercase hex, no ``PC-`` prefix and no dashes - the signed form."""
    text = str(pc_id or "").strip().lower()
    if text.startswith("pc-"):
        text = text[3:]
    return "".join(char for char in text if char.isalnum())


def _short(pc_id: Any) -> str:
    """``…a2b2e6698`` - a tail that fits a log line."""
    digits = _bare(pc_id)
    if not digits:
        return ""
    return "..." + digits[-12:] if len(digits) > 12 else digits


def _pc_matches(signed: Any, actual: Any) -> bool:
    """Does this machine satisfy the id the seller signed?

    The seller only ever sees the short 16-hex ``OC-`` display id, so a signed
    row may carry either that prefix or a full 64-hex hash.  A short id is
    satisfied when the machine's real hash **starts with** it - the other 48
    characters never leave the PC.  An empty signed id never matches (the
    caller treats "no binding" separately).
    """
    want = _bare(signed).upper()
    have = _bare(actual).upper()
    if not want or not have:
        return False
    if len(want) >= PC_ID_DISPLAY_DIGITS:
        return have.startswith(want)
    return want == have


def _is_seed_document(text: str) -> bool:
    """True for the Gist's untouched seed document (JSON, but no ``rows``).

    Until the seller presses *Publish* once, the licence Gist holds
    ``{"updated_at": …, "licenses": []}``.  That is "nothing published yet", not
    a broken list, so the customer is told the key is not on the server instead
    of being shown a parser message.
    """
    try:
        raw = json.loads(str(text or "").lstrip("\ufeff"))
    except Exception:
        return False
    return isinstance(raw, dict) and "rows" not in raw


def _result(ok: bool, code: str, reason: str, **extra: Any) -> Dict[str, Any]:
    """One verdict.  ``trusted`` mirrors ``ok`` so both call styles work."""
    verdict: Dict[str, Any] = {
        "ok": bool(ok),
        "trusted": bool(ok),
        "licensed": bool(ok),
        "unlocked": False,
        "code": code,
        "state": code,
        "reason": str(reason or ""),
        "expiry": "",
        "days_left": None,
        "lifetime": False,
        "key_hint": "",
        "pc_id": "",
        "pc_short": "",
        "online": "skipped",
        "checked_at": "",
    }
    verdict.update(extra)
    return verdict


class Guard:
    """The customer-side licence gate (one instance per app, shared by threads)."""

    def __init__(
        self,
        state_dir: str,
        *,
        public_key_pem: Optional[str] = None,
        repo: str = "",
        path: str = "",
        branch: str = "",
        gist_id: str = "",
        gist_file: str = "",
        offline_grace_days: int = OFFLINE_GRACE_DAYS,
        pc_id_fn: Optional[Callable[[str], str]] = None,
        clock: Optional[Callable[..., Dict[str, Any]]] = None,
        fetcher: Optional[Fetcher] = None,
        logger: Any = None,
        purge_on_refusal: bool = False,
        integrity_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.state_dir = str(state_dir or "state")
        self.repo = str(repo or pubkey_module.LEDGER_REPO)
        self.path = str(path or pubkey_module.LEDGER_PATH)
        self.branch = str(branch or pubkey_module.LEDGER_BRANCH)
        # The online licence database is one **secret Gist** (``msguard.gist``):
        # no token, one ``GET``, and the answer is the bytes the seller just
        # published.  The repository route stays as the fallback for a build
        # with no gist id (an older checkout / a test that injects a fetcher).
        self.gist_id = str(gist_id or pubkey_module.GIST_ID or "").strip()
        self.gist_file = str(gist_file or pubkey_module.GIST_FILE or "").strip()
        self.offline_grace_days = max(0, int(offline_grace_days))
        # A strict build never keeps a record the seller's own list has already
        # refused: the sealed file is deleted the moment the answer is final, so
        # a restart (or a later offline start) cannot fall back to the cached
        # row and quietly run a revoked key.
        self.purge_on_refusal = bool(purge_on_refusal)
        # Layer 4: a shipped build couples its anti-tamper verdict to the
        # licence gate.  ``integrity_fn`` returns integrity.preflight()'s dict;
        # a tampered install must FAIL the licence check, not merely warn.
        # Source runs (no frozen build) inject nothing and are never checked.
        self._integrity_fn = integrity_fn
        self.logger = logger
        self._pc_id_fn = pc_id_fn
        self._clock_fn = clock
        self._fetcher = fetcher
        self._lock = threading.RLock()
        self._pc_id = ""
        self._public_key: Optional[rsa.PublicKey] = None
        self._public_key_error = ""
        # ``public_key_pem=None`` means "use the key embedded in this build".
        # An explicit empty string is the *no key installed* case (a dev build,
        # and what the tests pin), and must NOT silently fall back to the
        # module constant - otherwise generating a real key quietly turns every
        # "unconfigured build" test into a licensed one.
        self._pem = "" if public_key_pem is None else str(public_key_pem).strip()
        self._pem_is_explicit = public_key_pem is not None
        self.store = GuardStore(self.state_dir, "")

    # ------------------------------------------------------------------
    # Local deactivation marker
    # ------------------------------------------------------------------
    @property
    def _deactivated_flag(self) -> str:
        """Path of the local deactivation marker (beside ``guard.bin``).

        Resolved from :attr:`state_dir` - the **same** directory helper the
        sealed record uses (``GuardStore`` joins ``state_dir`` / ``guard.bin``),
        which in a frozen build is ``<exe dir>/state`` via
        ``main_web._app_root`` (``sys.executable``'s folder), never ``__file__``
        or ``_MEIPASS``.  Keeping both in one folder is what makes the marker
        survive a restart that would otherwise auto-restore.
        """
        return os.path.join(self.state_dir, DEACTIVATED_FLAG)

    def _write_flag(self, path: str) -> None:
        """Record the deactivation (and the PC ID that asked for it).

        The PC ID is kept so a support log can tell "this machine logged
        itself out" from a missing or stale seal.  Writing it must never
        break deactivation, so any error is swallowed.
        """
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            pc = self._pc_id or ""
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("deactivated\n")
                if pc:
                    handle.write(f"pc_id={pc}\n")
                    try:
                        from msguard import hwid

                        handle.write(f"pc_display={hwid.format_pc_id(pc)}\n")
                    except Exception:
                        pass
            self._log("info", "licence: deactivation marker written: %s", path)
        except Exception:
            self._log("warning", "licence: could not write deactivation marker: %s", path)
            pass  # best effort - never break deactivation on a write error

    @staticmethod
    def _clear_flag(path: str) -> None:
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

    def _clear_flag_logged(self, path: str) -> None:
        """Clear the marker, logging the path that was removed."""
        existed = os.path.exists(path)
        self._clear_flag(path)
        if existed:
            self._log("info", "licence: deactivation marker cleared: %s", path)

    def _is_deactivated(self) -> bool:
        """True when the user logged this PC out locally (Deactivate).

        While the marker exists, :meth:`auto_restore` is skipped so the app
        stops at the key-entry screen instead of silently re-restoring the
        licence this PC just asked to forget.  It is cleared by a successful
        :meth:`activate` or an explicit :meth:`restore_from_ledger`.
        """
        flag = self._deactivated_flag
        found = os.path.exists(flag)
        # One log line per check so a portable-build support ticket can be
        # answered from the log alone: the marker must sit beside guard.bin
        # (the same state folder), never in _MEIPASS or the CWD.
        self._log(
            "debug" if not found else "info",
            "licence: deactivation marker %s: %s",
            "present" if found else "absent",
            flag,
        )
        return found

    # ------------------------------------------------------------------
    # Machinery
    # ------------------------------------------------------------------
    @property
    def pc_id(self) -> str:
        """This machine's ``PC_ID`` (cached; ``""`` when the probe failed)."""
        if self._pc_id:
            return self._pc_id
        with self._lock:
            if self._pc_id:
                return self._pc_id
            try:
                if self._pc_id_fn is not None:
                    found = str(self._pc_id_fn(self.state_dir) or "")
                else:
                    from msguard import hwid

                    found = hwid.pc_id(self.state_dir)
            except Exception as exc:
                self._log("warning", "licence: PC_ID probe failed: %s", exc)
                return ""
            self._pc_id = found
            self.store.set_pc_id(found)
            return found

    @property
    def pc_id_display(self) -> str:
        """``OC-XXXX-XXXX-XXXX`` - what the customer reads to the seller."""
        try:
            from msguard import hwid

            return hwid.format_pc_id(self.pc_id)
        except Exception:
            return ""

    @property
    def public_key(self) -> Optional[rsa.PublicKey]:
        """The seller's public key, or ``None`` when this build has none."""
        if self._public_key is not None:
            return self._public_key
        with self._lock:
            if self._public_key is not None:
                return self._public_key
            text = self._pem if self._pem_is_explicit else str(
                pubkey_module.PUBLIC_KEY_PEM or ""
            ).strip()
            if not text:
                return None
            try:
                self._public_key = rsa.load_public_key(text)
            except Exception as exc:
                self._public_key_error = str(exc)
                self._log("error", "licence: the built-in public key is unreadable: %s", exc)
                return None
            return self._public_key

    def _log(self, level: str, message: str, *args: Any) -> None:
        if self.logger is None:
            return
        try:
            writer = getattr(self.logger, level, None) or self.logger.info
            writer(message, *args)
        except Exception:
            pass

    def _clock(self, allow_network: bool) -> Dict[str, Any]:
        """Best-effort "now": ``{"now", "source", "network"}``."""
        try:
            if self._clock_fn is not None:
                return self._clock_fn(allow_network=allow_network)
            return nettime.current_time(allow_network=allow_network)
        except Exception:
            return {"now": nettime.utc_now(), "source": "local", "network": False}

    def _fetch_ledger(self) -> Dict[str, Any]:
        """Read the published ledger; a failure is a dict, never an exception."""
        try:
            if self._fetcher is not None:
                # Injected transport (tests, or a build that mirrors the Gist).
                target = self.gist_id or self.repo
                return self._fetcher(target, self.gist_file or self.path, self.branch)
            if self.gist_id:
                return gistapi.read_gist(self.gist_id, self.gist_file or gistapi.GIST_FILE)
            return gitapi.read_public_text(self.repo, self.path, self.branch)
        except Exception as exc:
            return {
                "ok": False,
                "offline": True,
                "error": f"cannot reach GitHub ({exc.__class__.__name__})",
            }

    @staticmethod
    def _plan_label(row: Dict[str, Any]) -> str:
        """``1 year (366 days)`` - the term the seller actually minted.

        Read from the signed row itself (``issued_at`` → ``expiry``), so the
        licence card can never show a plan the customer did not buy.  ``""``
        when the row carries no usable dates.
        """
        expiry = str(row.get("expiry") or "")
        if not expiry:
            return ""
        if ledger.is_lifetime(expiry):
            return "Lifetime"
        start = ledger.parse_date(str(row.get("issued_at") or ""))
        end = ledger.parse_date(expiry)
        if start is None or end is None:
            return ""
        days = (end - start).days
        if days <= 0:
            return ""
        # The key maker mints 31 / 93 / 366 days (one / three / twelve months);
        # a day either side still reads as the preset the seller picked.
        for label, span in (("1 year", 366), ("6 months", 183), ("3 months", 93), ("1 month", 31)):
            if abs(days - span) <= 3:
                return f"{label} ({days} days)"
        return f"{days} days"

    @staticmethod
    def _row_details(row: Dict[str, Any], today: Optional[Any] = None) -> Dict[str, Any]:
        """The presentation fields of a verified row (expiry / days left)."""
        expiry = str(row.get("expiry") or "")
        lifetime = bool(ledger.is_lifetime(expiry))
        left = ledger.days_left(expiry, today)
        return {
            "expiry": expiry,
            "expires_at": expiry,
            "lifetime": lifetime,
            "days_left": left,
            "key_hint": str(row.get("key_hint") or ""),
            "customer": str(row.get("customer") or ""),
            "plan": Guard._plan_label(row),
        }

    @staticmethod
    def _network_expired(row: Dict[str, Any], network_date: Any) -> str:
        """The expiry when the network's own clock says the term has run out.

        The customer can set the PC clock back; the ``Date`` header of the
        Gist answer cannot be moved.  ``""`` means "not proven expired here" -
        the local clock and the row's expiry still decide, exactly as before.
        """
        expiry = str(row.get("expiry") or "")
        if not expiry or ledger.is_lifetime(expiry):
            return ""
        moment = nettime.parse_http_date(str(network_date or ""))
        target = ledger.parse_date(expiry)
        if moment is None or target is None:
            return ""
        return expiry if moment.date() > target else ""

    @staticmethod
    def _proven_moment(
        network_date: Any, clock: Optional[Dict[str, Any]] = None
    ) -> Optional[datetime]:
        """The moment the *network* proved for this check, or ``None``.

        The ``Date`` header of the ledger answer comes with the very bytes we
        verified, so it comes first; a network clock probe is the fallback.
        The PC's own clock is never a substitute - it is the thing a customer
        moves with the Windows date picker, and the stamps written from it are
        what :func:`nettime.rollback_detected` and :meth:`_too_stale` compare a
        later (offline) start against.
        """
        moment = nettime.parse_http_date(str(network_date or ""))
        if moment is None and isinstance(clock, dict) and clock.get("network"):
            candidate = clock.get("now")
            moment = candidate if isinstance(candidate, datetime) else None
        return moment

    @staticmethod
    def _proven_stamp(network_date: Any, clock: Optional[Dict[str, Any]] = None) -> str:
        """What :meth:`_proven_moment` found, as a stored stamp (``""`` if none)."""
        moment = Guard._proven_moment(network_date, clock)
        return nettime.stamp(moment) if moment is not None else ""

    # ------------------------------------------------------------------
    # The gate
    # ------------------------------------------------------------------
    def status(self, check_online: bool = True) -> Dict[str, Any]:
        """Decide whether this PC may run.  Never raises, never blocks long.

        On a strict build (:attr:`purge_on_refusal`) a *final* refusal -
        revoked, expired, deleted from the seller's list, bound to another PC -
        also deletes the sealed activation record here, so the answer the app
        shows is the answer every later start sees.
        """
        with self._lock:
            try:
                # Layer 4: in a shipped build the anti-tamper verdict is part
                # of the licence verdict: a failed integrity check fails the
                # run instead of only warning.  Source runs are never gated
                # (there is nothing to protect) and an integrity crash is not
                # treated as tampering.
                if self._integrity_fn is not None:
                    try:
                        integrity = self._integrity_fn()
                    except Exception:  # noqa: BLE001 - never brick on a crash
                        integrity = None
                    if isinstance(integrity, dict) and not integrity.get("ok"):
                        self._log(
                            "warning",
                            "licence: integrity check failed (%s) - refusing to run",
                            integrity.get("code") or "tampered",
                        )
                        return _result(
                            False,
                            CODE_TAMPERED,
                            "this installation failed its integrity check - "
                            "reinstall the official release",
                            pc_id=self._pc_id,
                        )
                verdict = self._purge_record(self._status(bool(check_online)))
                if check_online and (verdict.get("licensed") or verdict.get("unlocked")):
                    # One source of truth: a live check that says "licensed"
                    # must leave a seal the *local* gate reads the same way.
                    # If the two disagree the saved record wins - that is the
                    # verdict the extraction runner will see on the next RUN.
                    local = self._status(False)
                    if not (local.get("licensed") or local.get("unlocked")):
                        self._log(
                            "warning",
                            "licence: online verdict (%s) and saved record (%s) "
                            "disagree - using the saved record's verdict",
                            verdict.get("code"), local.get("code"),
                        )
                        verdict = self._purge_record(local)
                return verdict
            except Exception as exc:  # a licence read must never break the app
                self._log("error", "licence: status crashed: %s", exc)
                return _result(
                    False,
                    CODE_TAMPERED,
                    f"the activation record could not be checked ({exc.__class__.__name__})",
                    pc_id=self._pc_id,
                )

    def _purge_record(self, status: Dict[str, Any]) -> Dict[str, Any]:
        """Delete ``state/guard.bin`` when the seller's answer is final.

        Only :data:`PURGE_CODES` qualify, and only when the verdict is a real
        refusal (never the ``unlocked`` developer build).  An outage, a forged
        list or an unreadable file keeps the record: those must not cost a
        paying customer their activation.
        """
        if not self.purge_on_refusal:
            return status
        if status.get("licensed") or status.get("unlocked"):
            return status
        code = str(status.get("code") or "")
        if code not in PURGE_CODES:
            return status
        try:
            self.store.clear()
        except Exception as exc:  # a failed delete must not break the verdict
            self._log("warning", "licence: could not remove the sealed record: %s", exc)
            return status
        self._log(
            "warning",
            "licence: %s - the activation record was deleted from this PC",
            code,
        )
        verdict = dict(status)
        verdict["purged"] = True
        return verdict

    @staticmethod
    def _restorable(record: Optional[Dict[str, Any]]) -> bool:
        """Could a missing / keyless seal still be recovered from the ledger?"""
        if not record:
            return True
        if keyfmt.is_valid_key(str(record.get("key") or "")):
            return False        # a normal activation: nothing to restore
        return True

    def _repair_record(
        self, record: Dict[str, Any], base: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Re-verify a damaged / schema-mismatched seal against the signed list.

        Only an online path calls this.  A record that still carries a usable
        key is rebuilt through the *same* chain as :meth:`activate`; one without
        a key (a restored seal, or a file that could not be opened at all) is
        matched by device binding through :meth:`auto_restore`.  Neither path
        writes anything unless the seller's signed list proves an active,
        correctly bound, unexpired row for this PC.
        """
        key = str(record.get("key") or "")
        if keyfmt.is_valid_key(key):
            try:
                canonical = keyfmt.normalize_key(key)
            except keyfmt.KeyFormatError:
                canonical = ""
            if canonical:
                return self._activate_key(
                    canonical, base, clear_deactivation=False, repaired=True
                )
        verdict = self.auto_restore()
        if verdict.get("licensed"):
            verdict = dict(verdict)
            verdict["repaired"] = True
        return verdict

    def _status(self, check_online: bool) -> Dict[str, Any]:
        key = self.public_key
        pc = self.pc_id
        base: Dict[str, Any] = {
            "pc_id": pc,
            "pc_short": _short(pc),
            "ledger": pubkey_module.ledger_location(),
        }
        if key is None:
            # A build without a key cannot check anything.  Locking the app
            # would brick every developer build and every rebuild that forgot
            # the generator, so it runs and says why.
            return _result(
                True,
                CODE_NOT_CONFIGURED,
                "this build carries no licence public key - running unlocked",
                **{**base, "unlocked": True},
            )

        record = self.store.load()
        problem = self.store.problem
        restored = False
        damaged_hint = (
            "the activation record on this PC could not be read after an "
            "update - press Check again to re-verify it against the seller's "
            "list, or enter your licence key again"
        )
        final = (
            CODE_REVOKED, CODE_EXPIRED, CODE_NOT_LISTED,
            CODE_WRONG_DEVICE, CODE_NOT_ACTIVE,
        )
        if problem == PROBLEM_NEWER_VERSION:
            # Never trust a schema from a newer build: it may mean something
            # this build cannot check.  An online repair may still replace it.
            if not check_online:
                return _result(False, CODE_TAMPERED, damaged_hint, **base)
        if not check_online and problem and problem != PROBLEM_MISSING and self.store.exists:
            # RUN is local-only: it cannot repair, but it must not turn a
            # damaged seal into "not activated" and hide the real problem.
            return _result(False, CODE_TAMPERED, damaged_hint, **base)
        if problem and check_online and not self._is_deactivated():
            self._log(
                "warning",
                "licence: activation record needs re-verification (problem=%s)",
                problem,
            )
            repaired = self._repair_record(record, base)
            if repaired.get("licensed") and not repaired.get("error"):
                return repaired
            if repaired.get("code") in final:
                return repaired
            if problem in (PROBLEM_UNREADABLE, PROBLEM_OTHER_PC) and self.store.exists:
                return _result(False, CODE_TAMPERED, damaged_hint, **base)

        if check_online and self._restorable(record):
            # A freshly formatted PC has no seal; one that was restored has a
            # seal without a plain key (the published list only carries hashes).
            # Either way the licence may still be sitting in the seller's list
            # under this exact hardware id - look before sending the customer
            # back to the activation screen to type a key they may not have.
            restored = self.auto_restore()
            if restored.get("licensed") and not restored.get("error"):
                return restored
            # A refusal the seller caused (revoked / expired / wrong device)
            # must be reported as such, not as a damaged local record.
            if restored.get("code") in (
                CODE_REVOKED,
                CODE_EXPIRED,
                CODE_NOT_LISTED,
                CODE_WRONG_DEVICE,
                CODE_NOT_ACTIVE,
            ):
                return restored
            if not record:
                return _result(
                    False,
                    CODE_UNLICENSED,
                    "this PC is not activated - enter your licence key to start",
                    **base,
                )

        if not record:
            return _result(
                False,
                CODE_UNLICENSED,
                "this PC is not activated - enter your licence key to start",
                **base,
            )

        license_key = str(record.get("key") or "")
        if not keyfmt.is_valid_key(license_key):
            if str(record.get("source") or "") == "restored":
                # Legitimate: the row was matched by device binding, and the
                # ledger never carries the plain key.  The signature chain in
                # auto_restore already proved it.
                license_key = ""
                restored = True
            else:
                self._log(
                    "warning",
                    "licence: activation record has no usable key (%s) - "
                    "re-activation is required",
                    str(record.get("source") or "-"),
                )
                return _result(
                    False,
                    CODE_TAMPERED,
                    "the activation record on this PC is damaged - press "
                    "Check again to re-verify it, or enter your licence key again",
                    **base,
                )

        bound = str(record.get("pc_id") or "")
        if not pc:
            return _result(
                False,
                CODE_NO_PC,
                "this PC's hardware id could not be read - ask the seller for help",
                **{**base, "key_hint": keyfmt.key_hint(license_key)},
            )
        if not _pc_matches(bound, pc):
            return _result(
                False,
                CODE_WRONG_DEVICE,
                "this licence belongs to another PC"
                + (f" (activated on {_short(bound)})" if bound else ""),
                **{**base, "key_hint": keyfmt.key_hint(license_key)},
            )

        row = record.get("row")
        if not isinstance(row, dict) or not row:
            return _result(
                False,
                CODE_TAMPERED,
                "the activation record carries no licence - activate again",
                **{**base, "key_hint": keyfmt.key_hint(license_key)},
            )
        if restored:
            # No plain key exists for a restored seal, so verify the row the
            # way it was proved at restore time: the signed document must still
            # verify and must still contain this exact row.  That is the same
            # document signature check the online path makes, not a bypass.
            proof = str(record.get("restore_document") or "")
            if not proof:
                return _result(
                    False,
                    CODE_TAMPERED,
                    "the restored activation record has no proof - press "
                    "Check again to re-verify it against the seller's list",
                    **base,
                )
            try:
                document = ledger.loads(proof)
            except Exception as exc:
                return _result(
                    False, CODE_TAMPERED,
                    f"the stored licence proof could not be read ({exc})", **base,
                )
            good, why = ledger.verify_document(key, document)
            if not good:
                self._log("warning", "licence: stored proof refused: %s", why)
                return _result(
                    False, CODE_TAMPERED,
                    f"the stored licence proof does not verify ({why})", **base,
                )
            wanted = ledger.canonical_json(row)
            if not any(
                isinstance(candidate, dict)
                and ledger.canonical_json(candidate) == wanted
                for candidate in (document.get("rows") or [])
            ):
                return _result(
                    False, CODE_TAMPERED,
                    "the stored licence row is not in the seller's signed list",
                    **base,
                )
        else:
            row_ok, row_why = ledger.verify_row(key, row, license_key)
            if not row_ok:
                self._log("warning", "licence: stored row refused: %s", row_why)
                return _result(
                    False,
                    CODE_TAMPERED,
                    f"the stored licence does not match its signature ({row_why})",
                    **{**base, "key_hint": keyfmt.key_hint(license_key)},
                )
        row_pc = _bare(str(row.get("pc_id") or ""))
        if row_pc and not _pc_matches(row_pc, pc):
            return _result(
                False,
                CODE_WRONG_DEVICE,
                "this key is bound to another PC in the seller's list",
                **{**base, "key_hint": keyfmt.key_hint(license_key)},
            )

        clock = self._clock(allow_network=check_online)
        now = clock.get("now") or nettime.utc_now()
        today = nettime.today_from(now)
        details = self._row_details(row, today)
        details["key_hint"] = details.get("key_hint") or keyfmt.key_hint(license_key)

        if nettime.rollback_detected(record.get("last_seen"), now):
            return _result(
                False,
                CODE_ROLLBACK,
                "this PC's clock is behind the last date it reported - set the "
                "date and time correctly and try again",
                **{**base, **details, "checked_at": str(record.get("last_check") or "")},
            )
        return self._status_from_row(
            row, record, details, clock, check_online, base, restored=restored
        )

    def _status_from_row(
        self,
        row: Dict[str, Any],
        record: Dict[str, Any],
        details: Dict[str, Any],
        clock: Dict[str, Any],
        check_online: bool,
        base: Dict[str, Any],
        restored: bool = False,
    ) -> Dict[str, Any]:
        """Adopt the online answer when there is one, then judge the row."""
        online = "skipped"
        checked_at = str(record.get("last_check") or "")
        row = dict(row)
        if check_online:
            # A restored seal has no plain key (the published list only carries
            # hashes).  Looking it up with "" would report "not listed" and
            # purge a perfectly valid licence on the next Check again, so match
            # by this PC's hardware id instead - the same bound-row chain
            # auto_restore used when the seal was written.
            live = (
                self._online_row_for_pc()
                if restored else self._online_row(str(record.get("key") or ""))
            )
            online = str(live.get("online") or "offline")
            if live.get("row") is not None:
                row = live["row"]
                # What lands on disk is the network's time, never this PC's -
                # see _remember.  `checked_at` reports the stored proof.
                checked_now = self._remember(
                    row,
                    str(live.get("sha") or ""),
                    str(live.get("checked_at") or ""),
                    restore_document=(
                        str(live.get("document") or "") if restored else ""
                    ),
                    verified=self._proven_moment(live.get("date"), clock),
                    previous=record,
                )
                if checked_now:
                    checked_at = checked_now
                details = self._row_details(row, nettime.today_from(clock.get("now")))
                details["key_hint"] = details.get("key_hint") or keyfmt.key_hint(
                    str(record.get("key") or "")
                )
            elif live.get("refuse"):
                return _result(
                    False,
                    str(live.get("code") or CODE_REVOKED),
                    str(live.get("reason") or ""),
                    **{**base, **details, "online": online, "checked_at": checked_at},
                )

        details["online"] = online
        details["checked_at"] = checked_at
        # Strict: only an explicitly "active" row may run.  A row that is
        # revoked, pending, or carries any other status never activates, and a
        # key that was generated in KeyMaker but never published is simply not
        # in the live ledger at all (the row-not-found branch above).
        status = str(row.get("status") or "").strip().lower()
        if status == ledger.STATUS_REVOKED:
            return _result(
                False,
                CODE_REVOKED,
                "this licence was revoked by the seller",
                **{**base, **details},
            )
        if status != ledger.STATUS_ACTIVE:
            return _result(
                False,
                CODE_NOT_ACTIVE,
                "Key not published or not active on server",
                **{**base, **details},
            )
        if not details.get("lifetime") and (details.get("days_left") or 0) < 0:
            return _result(
                False,
                CODE_EXPIRED,
                f"this licence expired on {details.get('expiry')}",
                **{**base, **details},
            )
        # The staleness cut-off must fire for EVERY fetch that produced no
        # fresh proven row - not only a clean outage.  A corrupt or badly
        # signed ledger (bad_document / bad_signature) used to skip this
        # check entirely, so a cached row could stand forever: a revoked or
        # expired licence ran indefinitely while the Gist stayed broken.
        if online in ("offline", "skipped", "bad_document", "bad_signature") \
                and self._too_stale(record, clock):
            return _result(
                False,
                CODE_STALE,
                f"the licence could not be refreshed for over "
                f"{self.offline_grace_days} days - connect to the internet and "
                f"start the app again",
                **{**base, **details},
            )
        return _result(True, CODE_OK, "", **{**base, **details})

    # ------------------------------------------------------------------
    # The published ledger
    # ------------------------------------------------------------------
    @staticmethod
    def _restore_candidates(document: Dict[str, Any], pc: str) -> list:
        """Active (or revoked) rows bound to ``pc``, best first.

        A restored seal never knows the plain key, so this is the only honest
        way to find its row again.  Both :meth:`auto_restore` and the online
        re-check of a restored seal use this one ordering.
        """
        candidates = ledger.rows_for_pc(document, pc)
        usable = [
            row for row in candidates
            if str(row.get("status") or "").strip().lower()
            in (ledger.STATUS_ACTIVE, ledger.STATUS_REVOKED)
        ]
        usable.sort(
            key=lambda row: (
                str(row.get("status") or "").strip().lower() != ledger.STATUS_ACTIVE,
                str(row.get("expiry") or ""),
            )
        )
        return usable

    def _online_row_for_pc(self) -> Dict[str, Any]:
        """The seller's current row for a restored seal, matched by PC id.

        :meth:`_online_row` looks a row up by ``key_hash``; a restored seal has
        no plain key, so that lookup would answer ``not_listed`` and purge a
        valid licence.  This walks the same signed document and device-binding
        chain :meth:`auto_restore` uses, and lets :meth:`_status_from_row`
        apply the usual status / expiry / network-clock checks to the result.
        """
        key = self.public_key
        if key is None:
            return {"online": "skipped"}
        fetched = self._fetch_ledger()
        if not fetched.get("ok"):
            self._log(
                "info",
                "licence: online check skipped (%s)",
                fetched.get("error") or "no answer",
            )
            return {"online": "offline"}
        try:
            document = ledger.loads(str(fetched.get("text") or ""))
        except ledger.LedgerError as exc:
            self._log("warning", "licence: the published list is unusable: %s", exc)
            return {"online": "bad_document"}
        valid, why = ledger.verify_document(key, document)
        if not valid:
            self._log("warning", "licence: the published list was refused: %s", why)
            return {"online": "bad_signature"}
        usable = self._restore_candidates(document, self.pc_id)
        if not usable:
            return {
                "online": "not_listed",
                "refuse": True,
                "code": CODE_NOT_LISTED,
                "reason": "this PC is no longer in the seller's licence list",
            }
        row = usable[0]
        expired_on = self._network_expired(row, fetched.get("date"))
        if expired_on:
            return {
                "online": "expired",
                "refuse": True,
                "code": CODE_EXPIRED,
                "reason": f"this licence expired on {expired_on}",
            }
        return {
            "online": str(fetched.get("source") or "api"),
            "row": row,
            "date": str(fetched.get("date") or ""),
            "sha": str(fetched.get("sha") or ""),
            "checked_at": self._proven_stamp(fetched.get("date")),
            # A restored seal proves its row with this signed document; keep it
            # in step with the row we are about to adopt, or the local gate
            # would compare a fresh row against an older proof and refuse it.
            "document": str(fetched.get("text") or ""),
        }

    def _online_row(self, license_key: str) -> Dict[str, Any]:
        """The seller's current row for ``license_key``, or why it is refused."""
        key = self.public_key
        if key is None:
            return {"online": "skipped"}
        fetched = self._fetch_ledger()
        if not fetched.get("ok"):
            self._log(
                "info",
                "licence: online check skipped (%s)",
                fetched.get("error") or "no answer",
            )
            return {"online": "offline"}
        try:
            document = ledger.loads(str(fetched.get("text") or ""))
        except ledger.LedgerError as exc:
            self._log("warning", "licence: the published list is unusable: %s", exc)
            return {"online": "bad_document"}
        valid, why = ledger.verify_document(key, document)
        if not valid:
            # A forged list must never be able to revoke or renew anybody, so
            # the last proven row keeps standing.
            self._log("warning", "licence: the published list was refused: %s", why)
            return {"online": "bad_signature"}
        live = ledger.find_row(document, license_key)
        if live is None:
            return {
                "online": "not_listed",
                "refuse": True,
                "code": CODE_NOT_LISTED,
                "reason": "this key is no longer in the seller's licence list",
            }
        row_ok, row_why = ledger.verify_row(key, live, license_key)
        if not row_ok:
            self._log("warning", "licence: published row refused: %s", row_why)
            return {
                "online": "bad_row",
                "refuse": True,
                "code": CODE_TAMPERED,
                "reason": f"the seller's row for this key does not verify ({row_why})",
            }
        row_pc = _bare(str(live.get("pc_id") or ""))
        if not row_pc:
            return {
                "online": "unbound",
                "refuse": True,
                "code": CODE_WRONG_DEVICE,
                "reason": "this key is not bound to a PC yet - ask the seller to bind it",
            }
        if row_pc and not _pc_matches(row_pc, self.pc_id):
            return {
                "online": "other_pc",
                "refuse": True,
                "code": CODE_WRONG_DEVICE,
                "reason": "the seller's list binds this key to a different PC",
            }
        expired_on = self._network_expired(live, fetched.get("date"))
        if expired_on:
            return {
                "online": "expired",
                "refuse": True,
                "code": CODE_EXPIRED,
                "reason": f"this licence expired on {expired_on}",
            }
        return {
            "online": str(fetched.get("source") or "api"),
            "row": live,
            "date": str(fetched.get("date") or ""),
            "sha": str(fetched.get("sha") or ""),
            "checked_at": self._proven_stamp(fetched.get("date")),
        }

    def _remember(
        self,
        row: Dict[str, Any],
        sha: str,
        checked_at: str,
        restore_document: str = "",
        verified: Optional[datetime] = None,
        previous: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Persist what the seller's list just said (proof for the next start).

        ``verified`` is the moment the network proved for *this* check - the
        ledger answer's ``Date``, else a network clock probe.  That is what gets
        stored: a stamp read off the PC's own clock could be moved back with
        the Windows date picker, and ``last_seen`` / ``last_check`` are exactly
        what :func:`nettime.rollback_detected` and :meth:`_too_stale` compare a
        later offline start against.

        Both stamps are clamped forward against the record on disk
        (:func:`nettime.latest`), so an older answer - or a probe that failed
        while the ledger still replied - can never move them backwards.
        Returns the ``last_check`` that landed on disk (``""`` when the write
        failed).
        """
        proven = nettime.stamp(verified) if verified is not None else ""
        now = proven or nettime.stamp()
        prior = previous if isinstance(previous, dict) else {}
        last_check = nettime.latest(prior.get("last_check"), checked_at or now) or now
        fields: Dict[str, Any] = {
            "row": row,
            "ledger_sha": sha or "",
            "last_check": last_check,
            "last_seen": nettime.latest(prior.get("last_seen"), now) or now,
            "online_status": str(row.get("status") or ledger.STATUS_ACTIVE),
        }
        if restore_document:
            fields["restore_document"] = restore_document
        if not self.store.update(**fields):
            return ""
        return last_check

    def _too_stale(self, record: Dict[str, Any], clock: Dict[str, Any]) -> bool:
        """True when the last good online check is older than the grace.

        Fail closed: a record whose ``last_check`` is missing or unparseable
        has never proven anything recent, so its age is unknown - unknown age
        counts as stale, not as valid.  (The old ``return False`` let a seal
        with a corrupt stamp run offline forever.)
        """
        if self.offline_grace_days <= 0:
            return False
        last = nettime.parse_stamp(record.get("last_check"))
        if last is None:
            return True
        now = clock.get("now") or nettime.utc_now()
        try:
            age = (now - last).total_seconds() / 86400.0
        except Exception:
            return True
        return age > float(self.offline_grace_days)

    # ------------------------------------------------------------------
    # Activation
    # ------------------------------------------------------------------
    def activate(self, license_key: str) -> Dict[str, Any]:
        """Bind this PC to ``license_key`` (needs the internet, exactly once).

        The seller publishes a row per key that names the ``PC_ID`` it was
        minted for.  Activation proves the whole chain locally - document
        signature, row signature, key hash, PC_ID - and only then seals the
        record.  Nothing is written when a step fails, so a mistyped key can
        never leave a half-activated PC behind.
        """
        with self._lock:
            key = self.public_key
            pc = self.pc_id
            base: Dict[str, Any] = {"pc_id": pc, "pc_short": _short(pc)}
            if key is None:
                return _result(
                    True,
                    CODE_NOT_CONFIGURED,
                    "this build carries no licence public key - running unlocked",
                    **{**base, "unlocked": True},
                )
            try:
                canonical = keyfmt.normalize_key(str(license_key or ""))
            except keyfmt.KeyFormatError:
                return _result(
                    False,
                    CODE_BAD_KEY,
                    "that is not a licence key - it looks like MSH-XXXX-XXXX-XXXX-XXXX",
                    **base,
                )
            if not pc:
                return _result(
                    False,
                    CODE_NO_PC,
                    "this PC's hardware id could not be read - ask the seller for help",
                    **{**base, "key_hint": keyfmt.key_hint(canonical)},
                )
            return self._activate_key(canonical, base)

    def _activate_key(
        self,
        canonical: str,
        base: Dict[str, Any],
        *,
        clear_deactivation: bool = True,
        repaired: bool = False,
    ) -> Dict[str, Any]:
        """Verify a normalised key against the signed list, then seal it.

        Shared by :meth:`activate` and by the repair of a damaged local record:
        both walk exactly the same signature / device / status / expiry chain,
        so a recovery can never hand out a licence an ordinary activation would
        refuse.
        """
        key = self.public_key
        pc = self.pc_id
        fetched = self._fetch_ledger()
        if not fetched.get("ok"):
            return _result(
                False,
                CODE_OFFLINE,
                "activation needs an internet connection once - "
                + str(fetched.get("error") or "GitHub could not be reached"),
                **{**base, "key_hint": keyfmt.key_hint(canonical)},
            )
        text = str(fetched.get("text") or "")
        try:
            document = ledger.loads(text)
        except ledger.LedgerError as exc:
            if _is_seed_document(text):
                # The seller never published: the Gist still carries its
                # seed document, so no row can name this key.
                return _result(
                    False,
                    CODE_NOT_LISTED,
                    "Key not published or not active on server",
                    **{**base, "key_hint": keyfmt.key_hint(canonical)},
                )
            return _result(
                False,
                CODE_BAD_LEDGER,
                f"the seller's licence list could not be read ({exc})",
                **{**base, "key_hint": keyfmt.key_hint(canonical)},
            )
        valid, why = ledger.verify_document(key, document)
        if not valid:
            return _result(
                False,
                CODE_BAD_LEDGER,
                f"the seller's licence list failed its signature check ({why})",
                **{**base, "key_hint": keyfmt.key_hint(canonical)},
            )
        row = ledger.find_row(document, canonical)
        if row is None:
            # The most common cause by far: the key was generated in
            # KeyMaker but never published, so the live ledger does not
            # carry it.  Say that plainly - a key alone never activates.
            return _result(
                False,
                CODE_NOT_LISTED,
                "Key not published or not active on server",
                **{**base, "key_hint": keyfmt.key_hint(canonical)},
            )
        row_ok, row_why = ledger.verify_row(key, row, canonical)
        if not row_ok:
            return _result(
                False,
                CODE_TAMPERED,
                f"the seller's row for this key does not verify ({row_why})",
                **{**base, "key_hint": keyfmt.key_hint(canonical)},
            )
        verdict = self._accept_row(row, canonical, pc, fetched, base)
        if verdict.get("licensed"):
            # Recovery must not quietly undo an explicit Deactivate.
            if clear_deactivation:
                self._clear_flag_logged(self._deactivated_flag)
            if repaired:
                verdict = dict(verdict)
                verdict["repaired"] = True
                self._log(
                    "info",
                    "licence: damaged activation record repaired from the "
                    "seller's signed list key=%s",
                    verdict.get("key_hint") or "-",
                )
        return verdict

    def _accept_row(
        self,
        row: Dict[str, Any],
        license_key: str,
        pc: str,
        fetched: Dict[str, Any],
        base: Dict[str, Any],
        source: Optional[str] = None,
        restore_document: str = "",
    ) -> Dict[str, Any]:
        """Final device / expiry / status checks, then seal the record.

        ``source`` overrides the provenance written into the seal.  A restored
        licence must be marked ``"restored"``: the ledger never carries a plain
        key, so the local gate accepts an empty key **only** for that marker.
        Writing the fetcher's ``"api"`` instead made the UI's online check say
        "licensed" while the runner's local check said "damaged".
        """
        clock = self._clock(allow_network=True)
        # Activation writes the first ``last_seen`` / ``last_check`` this PC
        # will ever compare against, so it takes the same rule as _remember:
        # the ``Date`` the ledger answer carried, else a network probe, and
        # only then this machine's clock.
        now = (
            self._proven_moment(fetched.get("date"), clock)
            or clock.get("now")
            or nettime.utc_now()
        )
        details = self._row_details(row, nettime.today_from(now))
        details["key_hint"] = details.get("key_hint") or keyfmt.key_hint(license_key)

        row_pc = _bare(str(row.get("pc_id") or ""))
        if not row_pc:
            return _result(
                False,
                CODE_WRONG_DEVICE,
                "this key is not bound to a PC yet - send the seller your PC ID "
                "and ask them to bind it",
                **{**base, **details},
            )
        # The seller signs the **short** ``OC-`` display id (see
        # ``msguard.hwid.normalize_pc_id``), so the comparison has to be the
        # prefix rule ``_pc_matches`` uses everywhere else - a strict equality
        # against this machine's 64-hex hash would refuse every real key.
        if not _pc_matches(row_pc, pc):
            return _result(
                False,
                CODE_WRONG_DEVICE,
                "this key is bound to a different PC - send the seller your PC "
                "ID so they can move the licence",
                **{**base, **details},
            )
        # Strict: activation needs an explicitly "active" row.  A missing or
        # unknown status is NOT treated as active - a key is only live once the
        # seller has published it with status "active".
        status = str(row.get("status") or "").strip().lower()
        if status == ledger.STATUS_REVOKED:
            return _result(
                False,
                CODE_REVOKED,
                "this licence was revoked by the seller",
                **{**base, **details},
            )
        if status != ledger.STATUS_ACTIVE:
            return _result(
                False,
                CODE_NOT_ACTIVE,
                "Key not published or not active on server",
                **{**base, **details},
            )
        if not details.get("lifetime") and (details.get("days_left") or 0) < 0:
            return _result(
                False,
                CODE_EXPIRED,
                f"this licence expired on {details.get('expiry')}",
                **{**base, **details},
            )
        expired_on = self._network_expired(row, fetched.get("date"))
        if expired_on:
            return _result(
                False,
                CODE_EXPIRED,
                f"this licence expired on {expired_on}",
                **{**base, **details},
            )

        moment = nettime.stamp(now)
        saved = self.store.save(
            {
                "key": license_key,
                "pc_id": _bare(pc),
                "pc_display": self.pc_id_display,
                "row": row,
                "ledger_sha": str(fetched.get("sha") or ""),
                "activated_at": moment,
                "last_seen": moment,
                "last_check": moment,
                "online_status": status,
                "source": str(source or fetched.get("source") or "api"),
                # A restored seal has no plain key, so the local gate cannot
                # re-check the row signature.  Keep the signed document that
                # proved the row at restore time; the gate verifies its document
                # signature and that this exact row is one of its rows.
                "restore_document": str(restore_document or ""),
            }
        )
        if not saved:
            return _result(
                False,
                CODE_TAMPERED,
                "the activation could not be saved - check that the app's "
                "folder is writable",
                **{**base, **details},
            )
        # Deactivation is cleared by the *caller* that was authorised to do so:
        # a customer typing a key (_activate_key) or the explicit Restore button.
        # A schema repair must not quietly undo an earlier Deactivate.
        self._log(
            "info",
            "activation stored: key=%s pc=%s expires=%s",
            details.get("key_hint"),
            _short(pc),
            details.get("expiry") or "lifetime",
        )
        return _result(
            True,
            CODE_OK,
            "activated",
            **{
                **base,
                **details,
                "online": str(fetched.get("source") or "api"),
                "checked_at": moment,
            },
        )

    def auto_restore(self) -> Dict[str, Any]:
        """Re-activate this PC from the published ledger, without a key.

        A customer who formats Windows starts with no sealed record at all, and
        the seller may not be reachable.  The hardware id survives the format
        (see :mod:`msguard.hwid`), so the row that was minted for this machine
        is already in the live ledger - it only has to be found and re-sealed.

        This is **not** a bypass.  The same chain is walked as in
        :meth:`activate`: the document signature, the row signature, the device
        binding, ``status == "active"`` and the expiry are all checked before
        anything is written, and the seal only ever restores a licence this PC
        already held.  A row that is revoked, expired, unbound or bound to a
        different machine is refused exactly as it would be on activation.

        ``restored`` in the result says whether a seal was written.

        Skipped entirely while a local deactivation marker exists (see
        :meth:`deactivate`): the user asked this PC to forget its licence, so
        it must stop at the key-entry screen rather than quietly re-restore.
        The marker is cleared by :meth:`activate` or
        :meth:`restore_from_ledger`.
        """
        with self._lock:
            base: Dict[str, Any] = {"pc_id": self.pc_id, "pc_short": _short(self.pc_id)}
            if self._is_deactivated():
                return _result(
                    False,
                    CODE_UNLICENSED,
                    "this PC was deactivated - enter your licence key to start",
                    **{**base, "restored": False, "deactivated": True},
                )
            if self.public_key is None:
                return _result(
                    True,
                    CODE_NOT_CONFIGURED,
                    "this build carries no licence public key - running unlocked",
                    **{**base, "unlocked": True, "restored": False},
                )
            pc = self.pc_id
            if not pc:
                return _result(
                    False,
                    CODE_NO_PC,
                    "this PC's hardware id could not be read - ask the seller for help",
                    **base,
                )
            fetched = self._fetch_ledger()
            if not fetched.get("ok"):
                return _result(
                    False,
                    CODE_OFFLINE,
                    "restoring the licence needs an internet connection - "
                    "connect this PC and press Check again",
                    **base,
                )
            key = self.public_key
            document = ledger.loads(str(fetched.get("text") or ""))
            good, why = ledger.verify_document(key, document)
            if not good:
                return _result(
                    False,
                    CODE_BAD_LEDGER,
                    f"the published licence list could not be trusted ({why})",
                    **base,
                )

            # The ledger never carries the plain key (only its hash), so a
            # restored row is matched by the device binding alone.  The online
            # re-check of a restored seal uses this exact same ordering.
            usable = self._restore_candidates(document, pc)
            if not usable:
                return _result(
                    False,
                    CODE_NOT_LISTED,
                    "no licence is registered for this PC - paste your key, "
                    "or ask the seller to bind this machine",
                    **{**base, "restored": False},
                )

            row = usable[0]
            # No plain key exists in a published ledger - only its hash - so
            # the seal is written with an empty key and the row's own hint.
            verdict = self._accept_row(
                row, "", pc, fetched, dict(base), source="restored",
                restore_document=str(fetched.get("text") or ""),
            )
            if verdict.get("licensed"):
                self._log(
                    "info",
                    "licence restored for this PC without a key (pc=%s)",
                    _short(pc),
                )
                verdict = dict(verdict)
                verdict["restored"] = True
                verdict["reason"] = "licence restored from the seller's list"
            return verdict

    def refresh_online(self) -> Dict[str, Any]:
        """Force an online check now (the *Check again* button / the monitor)."""
        return self.status(check_online=True)

    def deactivate(self) -> None:
        """Forget this PC's activation (the seller can then move the key).

        Also writes a local deactivation marker so the next start does not
        silently :meth:`auto_restore` the licence this PC just asked to
        forget - Deactivate means "log this PC out", and it stays logged out
        until a key is entered or the customer explicitly asks to restore.
        This is purely local: it never revokes the key server-side (that is
        Revoke + Publish in KeyMaker).
        """
        with self._lock:
            self.store.clear()
            self.pc_id  # resolve (and cache) the PC ID so the marker records it
            self._write_flag(self._deactivated_flag)
            self._log("info", "licence: deactivated on this PC")

    def restore_from_ledger(self) -> Dict[str, Any]:
        """Explicitly re-restore from the seller's list (clears Deactivate).

        The activation screen's *Restore my licence* button.  Clears the local
        deactivation marker, then walks the same signed-ledger chain as
        :meth:`auto_restore`.  A restored licence re-writes :data:`DEACTIVATED_FLAG`-free
        state only when the ledger actually yields a live ``active`` row.
        """
        with self._lock:
            self._clear_flag_logged(self._deactivated_flag)
        return self.auto_restore()

    # ------------------------------------------------------------------
    # Presentation
    # ------------------------------------------------------------------
    def summary(self, status: Optional[Dict[str, Any]] = None) -> str:
        """``active · 34 days left · key …-4T6Z`` - one line for the log."""
        verdict = status if isinstance(status, dict) else self.status(check_online=False)
        code = str(verdict.get("code") or "")
        if verdict.get("unlocked"):
            return f"unlocked ({code})"
        if code != CODE_OK:
            return f"{code}: {verdict.get('reason') or 'not licensed'}"
        if verdict.get("lifetime"):
            left = "lifetime"
        else:
            days = verdict.get("days_left")
            left = f"{days} days left" if isinstance(days, int) else "no expiry"
        hint = str(verdict.get("key_hint") or "")
        return "active · " + left + (f" · key {hint}" if hint else "")
