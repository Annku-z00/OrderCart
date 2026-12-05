"""
whatsapp/neonize_client.py
==========================

The ``neonize`` transport for OrderCart.

WAHA was an HTTP bridge in a Docker container: every chat lookup, message
fetch and screenshot download paid a round-trip through it.  ``neonize`` runs
the WhatsApp multidevice protocol **in-process** through a native core, so
this module can read the local SQLite store written by
:mod:`whatsapp.neonize_store` and download media straight from WhatsApp.

It deliberately exposes the same surface :class:`WhatsAppAPIClient` does
(``get_chat_by_name``, ``get_messages``, ``download_media``, ``close``, the
session helpers) and returns the same *shapes*, so
:class:`core.orchestrator.Orchestrator` works unchanged and its fake-based
tests keep passing.  The engine is selected with
``whatsapp_api.provider: neonize``.

Lifecycle
---------
* one :class:`NeonizeSession` per WhatsApp account, kept alive for the whole
  process in a module-level registry (the QR view, the run and a later run all
  share the same paired device);
* the session connects on a background thread — ``NewClient.connect()`` is a
  blocking Go call — and turns ``HistorySyncEv`` / ``MessageEv`` into rows in
  ``state/wa_session.db`` + ``state/wa_messages.db``;
* media downloads go through a ``BoundedSemaphore`` sized by
  ``processing.ocr_workers`` (4 by default), so four chat workers can share
  one WebSocket without overwhelming it.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from whatsapp.neonize_store import (  # noqa: F401
    NeonizeStore,
    neonize_db_path,
    queue_session_file_deletions,
    session_is_pending_deletion,
    unwrap_edited_message,
)

logger = logging.getLogger(__name__)

#: How long a QR request waits for the first pairing code.
QR_WAIT_SECONDS = 30.0
#: How long the run waits for the socket to come up before declaring offline.
CONNECT_WAIT_SECONDS = 20.0
#: How long the run waits for the initial history sync after connecting.
HISTORY_WAIT_SECONDS = 45.0
#: Hard cap on one address-book refresh.  A sync that a stalled socket never
#: answers must not freeze the run; past this the call is abandoned and the
#: stored book is used as-is.
CONTACT_REFRESH_TIMEOUT_SECONDS = 15.0
#: How many times an empty address book is re-read before giving up.
_CONTACT_SYNC_ATTEMPTS = 5
#: Seconds between those re-reads (a fresh link delivers contacts late).
_CONTACT_SYNC_RETRY_SECONDS = 6.0
#: The app-state collections WhatsApp keeps in sync across devices.
#: ``regular_low`` carries the **contact names** — how the seller names a chat
#: with its internal order id — so a broken copy is why a renamed chat keeps
#: answering ``MISSING`` while the phone shows it perfectly.
APP_STATE_COLLECTIONS = (
    "regular_low",
    "regular_high",
    "regular",
    "critical_block",
    "critical_unblock_low",
)
#: Seconds to wait for the phone's recovery snapshot before re-checking.
APP_STATE_RECOVERY_WAIT_SECONDS = 45.0


# ---------------------------------------------------------------------------
# Session (one paired WhatsApp account)
# ---------------------------------------------------------------------------

class NeonizeSession:
    """One neonize client plus its event handlers, shared process-wide."""

    def __init__(
        self,
        account: str,
        state_dir: str = "state",
        store: Optional[NeonizeStore] = None,
        log: Optional[logging.Logger] = None,
        download_workers: int = 4,
    ):
        self.account = str(account or "default")
        self.state_dir = os.path.abspath(str(state_dir or "state"))
        self.store = store if store is not None else get_store(self.state_dir, log)
        self.log = log or logger
        self.db_path = neonize_db_path(self.state_dir, self.account)

        self.client: Any = None
        self.thread: Optional[threading.Thread] = None
        self._start_lock = threading.RLock()

        self.connected = threading.Event()
        self.logged_in = threading.Event()
        self.stopped = threading.Event()
        self.history_done = threading.Event()
        self.first_history = threading.Event()
        self.contacts_done = threading.Event()
        #: Address-book state surfaced to the UI so the seller can see whether
        #: the store has contacts yet (a fresh link delivers them late).
        self.contacts_count = 0
        self.contacts_syncing = False
        #: App-state (contact names / chat settings) repair state.  ``None``
        #: means "not checked yet"; a failed check keeps the error text so the
        #: log and the account card can say *why* a chat is still MISSING.
        self.app_state_ok: Optional[bool] = None
        self.app_state_error = ""
        self.app_state_recovery: List[str] = []
        self.app_state_repairing = False
        self._app_state_lock = threading.RLock()

        self.last_qr = b""
        #: Monotonic timestamp of the newest pairing payload.  WhatsApp rotates
        #: the code every ~20 s; an older cached code is expired and must be
        #: replaced by a fresh connect instead of shown again.
        self.last_qr_at = 0.0
        self.qr_event = threading.Event()
        #: Seconds a single QR frame stays valid before WhatsApp rotates it
        #: (the first frame can last ~60 s, the refreshes ~20 s each).
        self.qr_expires_in = 20
        #: ``idle`` -> ``waiting_qr`` -> ``pairing`` (phone scanned) ->
        #: ``linked`` (login done).  ``expired`` means a frame timed out with
        #: no replacement yet, so the UI offers "Generate New QR".
        self.qr_state = "idle"
        #: Monotonic clock of the current frame (``None`` until one arrives).
        self.qr_frame_at: Optional[float] = None
        #: Monotonic clock of the previous frame, so a rotation is detectable.
        self.qr_prev_frame_at: Optional[float] = None
        #: The phone number that scanned the code / the linked JID.
        self.qr_phone = ""
        self.history_progress = -1
        self.status = "DISCONNECTED"
        #: The real transport exception (never "unknown error"), surfaced by
        #: the QR modal when the session cannot start or the socket dies.
        self.last_error = ""
        self.jid = ""
        self.push_name = ""

        #: Optional observers of live MessageEv (auto-reply, future rules).
        #: They run *after* the message was stored and never replace the
        #: storage handler, so adding/removing one can never lose a message.
        self._message_listeners: List[Callable[[Any, Any], None]] = []
        self._message_listeners_lock = threading.RLock()

        # Four chat workers share one socket: never let them all download at
        # once.  The orchestrator's ocr_workers setting decides the width.
        try:
            workers = max(1, min(8, int(download_workers)))
        except (TypeError, ValueError):
            workers = 4
        self.download_sem = threading.BoundedSemaphore(workers)
        self.download_workers = workers

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        """Connect the account (idempotent).  Returns immediately."""
        with self._start_lock:
            if self.thread is not None and self.thread.is_alive():
                return
            try:
                from neonize.client import NewClient
            except Exception as exc:  # pragma: no cover - install problem
                self.log.error("neonize is not importable: %s", exc)
                self.status = "ERROR"
                self.last_error = f"neonize is not importable: {exc}"
                self.store.upsert_account(self.account, status=self.status)
                raise

            self.connected.clear()
            self.logged_in.clear()
            self.stopped.clear()
            self.history_done.clear()
            self.first_history.clear()
            self.contacts_done.clear()
            self.app_state_ok = None
            self.app_state_error = ""
            self.app_state_recovery = []
            self.qr_event.clear()
            self.last_qr = b""
            self.last_qr_at = 0.0
            self.last_error = ""

            try:
                self.client = NewClient(self.db_path)
            except Exception as exc:
                self.status = "ERROR"
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.store.upsert_account(self.account, status=self.status)
                self.log.error(
                    "neonize: could not open session %s (%s): %s",
                    self.account, self.db_path, exc,
                )
                raise
            # The Go QR callback calls ``event._qr`` directly, so it must be
            # replaced with ``client.qr(...)`` — the generic event decorator
            # never sees it in this neonize version.
            self.client.qr(self._on_qr)

            from neonize.events import (
                ConnectedEv,
                DisconnectedEv,
                HistorySyncEv,
                LoggedOutEv,
                MessageEv,
                OfflineSyncCompletedEv,
                PairStatusEv,
            )

            self.client.event(ConnectedEv)(self._on_connected)
            self.client.event(DisconnectedEv)(self._on_disconnected)
            self.client.event(LoggedOutEv)(self._on_logged_out)
            self.client.event(PairStatusEv)(self._on_pair_status)
            self.client.event(HistorySyncEv)(self._on_history_sync)
            self.client.event(MessageEv)(self._on_message)
            self.client.event(OfflineSyncCompletedEv)(self._on_offline_sync_done)

            self.status = "STARTING"
            self.store.upsert_account(self.account, status=self.status)
            self.thread = threading.Thread(
                target=self._run,
                name=f"neonize-{self.account}",
                daemon=True,
            )
            self.thread.start()
            self.log.info("neonize: connecting account %s (%s)", self.account, self.db_path)

    def _run(self) -> None:
        try:
            self.client.connect()
        except Exception as exc:  # pragma: no cover - transport failure
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.log.warning(
                "neonize: connection for %s ended: %s", self.account, exc
            )
            self.status = "ERROR"
            self.store.upsert_account(self.account, status=self.status)
        finally:
            self.stopped.set()
            self.connected.clear()

    def stop(self, timeout: float = 10.0) -> None:
        """Disconnect the account and wait for the worker thread.

        ``client.disconnect()`` is called before ``client.stop()`` because the
        Go bridge's ``Stop`` only drops its map entry; the explicit disconnect
        closes the socket first so the worker thread can return promptly.  The
        Python reference is dropped afterwards as well — the Go store itself
        has no public close call, which is why the removal flow has a deferred
        file-cleanup journal for Windows.
        """
        client = self.client
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.stop()
            except Exception:
                pass
        thread = self.thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._start_lock:
            if thread is None or not thread.is_alive():
                self.client = None

    def wait_connected(self, timeout: float = CONNECT_WAIT_SECONDS) -> bool:
        return self.connected.wait(timeout)

    def wait_logged_in(self, timeout: float = CONNECT_WAIT_SECONDS) -> bool:
        if self.logged_in.is_set():
            return True
        return self.logged_in.wait(timeout)

    def wait_history(self, timeout: float = HISTORY_WAIT_SECONDS) -> bool:
        """Wait for the initial history sync.

        A first link can deliver several chunks; ``progress == 100`` (or the
        offline-sync-done event) closes it.  When the server sends nothing at
        all — because this store was already populated by an earlier run — the
        call returns ``False`` after ``timeout`` and the scan still proceeds
        with the local rows.
        """
        if self.history_done.wait(timeout):
            return True
        # The first chunk arrived but never reported 100%: give the writer a
        # moment, then continue.  Messages are upserted as they arrive.
        return self.first_history.is_set()

    def wait_for_qr(self, timeout: float = QR_WAIT_SECONDS) -> bytes:
        """Block until a pairing code arrives (or the timeout expires)."""
        if self.last_qr:
            return self.last_qr
        self.qr_event.wait(timeout)
        return self.last_qr

    def reset_qr(self) -> None:
        """Drop the current pairing payload so the next connect shows a fresh code."""
        self.last_qr = b""
        self.last_qr_at = 0.0
        self.qr_frame_at = None
        self.qr_prev_frame_at = None
        self.qr_state = "idle"
        self.qr_event.clear()

    def qr_status(self) -> Dict[str, Any]:
        """Live pairing status for the QR modal.

        Returns ``state`` (``waiting_qr`` / ``pairing`` / ``linked`` /
        ``expired``), the current QR as a PNG ``data:`` URL, the seconds left
        on the current frame, the linked phone and the last transport error.
        """
        now = time.monotonic()
        state = self.qr_state
        seconds_left = 0
        if state == "waiting_qr" and self.last_qr_at:
            seconds_left = int(self.qr_expires_in - (now - self.last_qr_at))
            if seconds_left <= 0:
                # No fresh frame replaced the code in time: it is dead, so the
                # UI dims it and offers "Generate New QR" instead of scanning.
                seconds_left = 0
                state = "expired"
        return {
            "state": state,
            "qr_base64": qr_png_data_url(self.last_qr) if self.last_qr else None,
            "seconds_left": seconds_left,
            "phone": self.qr_phone or self.jid,
            "push_name": self.push_name,
            "error": self.last_error,
            "status": self.status,
        }

    # -- event handlers --------------------------------------------------
    def _on_qr(self, _client: Any, data: bytes) -> None:
        try:
            payload = bytes(data or b"")
        except Exception:
            payload = b""
        now = time.monotonic()
        if self.last_qr_at and self.last_qr != payload:
            # A fresh frame replaced the previous one: remember when the old
            # one was shown so the UI can detect the rotation and reset its
            # countdown instead of showing a dead code.
            self.qr_prev_frame_at = self.last_qr_at
        self.last_qr = payload
        self.last_qr_at = now
        self.qr_frame_at = now
        self.qr_event.set()
        self.qr_state = "waiting_qr"
        self.status = "SCAN_QR_CODE"
        self.store.upsert_account(
            self.account, status=self.status,
            last_qr_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.log.info("neonize: QR requested for account %s", self.account)

    def _on_connected(self, _client: Any, _event: Any) -> None:
        self.connected.set()
        try:
            me = self.client.get_me()
            self.jid = str(getattr(getattr(me, "JID", None), "User", "") or "")
            server = str(getattr(getattr(me, "JID", None), "Server", "") or "")
            if self.jid and server:
                self.jid = f"{self.jid}@{server}"
            self.push_name = str(getattr(me, "PushName", "") or "")
        except Exception:
            self.jid = ""
            self.push_name = ""
        # ``Connected`` normally fires after authentication, but a transient
        # reconnect can land here first: only a logged-in socket is WORKING.
        was_pairing = self.qr_event.is_set() or self.status in (
            "SCAN_QR_CODE", "ERROR",
        )
        logged_in = False
        try:
            logged_in = bool(self.client.is_logged_in)
        except Exception:
            logged_in = True
        if logged_in:
            self.status = "WORKING"
            self.last_error = ""
            self.logged_in.set()
            self.qr_state = "linked"
            self.qr_phone = self.jid
        else:
            self.status = "SCAN_QR_CODE"
        self.store.upsert_account(
            self.account, jid=self.jid, push_name=self.push_name,
            status=self.status, initialized=1,
            last_seen_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.log.info("neonize: connected account %s as %s", self.account, self.push_name or self.jid)
        if logged_in:
            if was_pairing:
                _fire_linked(self.account)
            self._sync_contacts_async()
            # The contact names the run matches ids against arrive through the
            # app state, which whatsmeow can refuse forever ("mismatching
            # LTHash").  Repair it next to the address book.
            self.repair_app_state_async()

    def _on_pair_status(self, _client: Any, event: Any) -> None:
        """``PairStatusEv`` is neonize's pair-success/failure event.

        ``2`` is SUCCESS, ``1`` is ERROR in the bundled protobuf.  The event can
        arrive before ``ConnectedEv``, so set the logged-in flag here as well;
        otherwise the QR modal waits a full poll interval for an already-paired
        phone.
        """
        try:
            status = int(getattr(event, "Status", 0) or 0)
        except Exception:
            status = 0
        error = str(getattr(event, "Error", "") or "").strip()
        if status == 2:
            self.status = "WORKING"
            self.last_error = ""
            self.connected.set()
            self.logged_in.set()
            # PairSuccess: the phone scanned the code.  Show "pairing" until
            # ConnectedEv confirms a fully logged-in socket (which then flips
            # this to ``linked`` and fires the UI event).  Never downgrade an
            # already-linked session.
            if self.qr_state != "linked":
                self.qr_state = "pairing"
            self.store.upsert_account(
                self.account, status=self.status,
                last_seen_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            self.log.info("neonize: pair success for account %s", self.account)
        elif status == 1:
            self.status = "ERROR"
            self.last_error = error or "pairing failed"
            self.store.upsert_account(self.account, status=self.status)
            self.log.error(
                "neonize: pair failed for account %s: %s",
                self.account, self.last_error,
            )

    def _on_disconnected(self, _client: Any, _event: Any) -> None:
        self.status = "DISCONNECTED"
        self.connected.clear()
        # A dropped socket is not a logout, but the Go client is unusable
        # until it reconnects: keep the account from reading as WORKING (and
        # from a run being sent into it) while the download path re-establishes
        # the connection (see NeonizeClient.download_media).
        self.logged_in.clear()
        self.store.upsert_account(self.account, status=self.status)
        self.log.info("neonize: disconnected account %s", self.account)

    def _on_logged_out(self, _client: Any, _event: Any) -> None:
        self.status = "SCAN_QR_CODE"
        self.logged_in.clear()
        self.store.upsert_account(self.account, status=self.status)
        self.log.warning("neonize: account %s logged out", self.account)

    def _on_history_sync(self, _client: Any, event: Any) -> None:
        try:
            data = event.Data
        except Exception:
            return
        try:
            self.history_progress = int(getattr(data, "progress", 0) or 0)
        except Exception:
            self.history_progress = 0
        self.first_history.set()
        try:
            chats, messages = self.store.ingest_history_sync(self.account, data)
        except Exception as exc:  # pragma: no cover - storage failure
            self.log.warning("neonize: could not store history sync: %s", exc)
            return
        if chats or messages:
            self.log.debug(
                "neonize: history chunk for %s: %d chats, %d messages (progress=%s)",
                self.account, chats, messages, self.history_progress,
            )
        try:
            latest = bool(getattr(data, "isLatest", False))
        except Exception:
            latest = False
        if latest or self.history_progress >= 100:
            self.history_done.set()

    def _on_offline_sync_done(self, _client: Any, _event: Any) -> None:
        self.history_done.set()

    def add_message_listener(self, listener: Callable[[Any, Any], None]) -> None:
        """Observe live messages without replacing the storage handler."""
        with self._message_listeners_lock:
            if listener not in self._message_listeners:
                self._message_listeners.append(listener)

    def remove_message_listener(self, listener: Callable[[Any, Any], None]) -> None:
        with self._message_listeners_lock:
            if listener in self._message_listeners:
                self._message_listeners.remove(listener)

    def _on_message(self, _client: Any, event: Any) -> None:
        try:
            self.store.ingest_message_event(self.account, event)
        except Exception as exc:  # pragma: no cover - storage failure
            self.log.warning("neonize: could not store message: %s", exc)
        with self._message_listeners_lock:
            listeners = list(self._message_listeners)
        for listener in listeners:
            try:
                listener(_client, event)
            except Exception as exc:  # one bad observer must not break others
                self.log.warning("neonize: message listener failed: %s", exc)

    # -- address book ----------------------------------------------------
    def _sync_contacts_async(self) -> None:
        def _work() -> None:
            try:
                count = self.sync_contacts()
            except Exception as exc:
                self.log.warning("neonize: contact sync failed: %s", exc)
                count = 0
            finally:
                # Unblock the caller first: a run must not wait on the address
                # book, and the retries below keep filling it in the background.
                self.contacts_done.set()

            # A fresh link often delivers the address book *after* the socket is
            # up, so the first read comes back empty and every internal id ends
            # up MISSING (one-to-one chats are named by their contact).  Keep
            # asking until contacts land, instead of caching an empty book.
            attempt = 0
            while count == 0 and attempt < _CONTACT_SYNC_ATTEMPTS \
                    and not self.stopped.is_set():
                attempt += 1
                self.contacts_syncing = True
                time.sleep(_CONTACT_SYNC_RETRY_SECONDS)
                if self.stopped.is_set():
                    break
                try:
                    count = self.sync_contacts()
                except Exception as exc:
                    self.log.warning(
                        "neonize: contact sync retry failed: %s", exc
                    )
                    count = 0
            self.contacts_syncing = count == 0

        threading.Thread(
            target=_work, name=f"neonize-contacts-{self.account}", daemon=True
        ).start()

    def sync_contacts(self) -> int:
        """Copy the *saved* address book into ``wa_session.db`` (once)."""
        try:
            contacts = self.client.contact.get_all_contacts()
        except Exception as exc:
            self.log.warning("neonize: get_all_contacts failed: %s", exc)
            return 0
        entries: List[Dict[str, str]] = []
        for contact in contacts or []:
            try:
                jid = _jid_string(getattr(contact, "JID", None))
                info = getattr(contact, "Info", None)
                # WhatsApp's contact store carries far more than the phone's
                # address book: every group participant, channel subscriber,
                # broadcast recipient and unsaved chat partner the account has
                # ever seen.  OrderCart names internal ids against *saved*
                # numbers only, so drop everything else.
                if not _is_saved_phone_contact(jid, info):
                    continue
                entries.append({
                    "jid": jid,
                    "name": str(getattr(info, "FullName", "") or "").strip(),
                    "first_name": str(getattr(info, "FirstName", "") or "").strip(),
                    "full_name": str(getattr(info, "FullName", "") or "").strip(),
                    "push_name": str(getattr(info, "PushName", "") or "").strip(),
                })
            except Exception:
                continue
        # Replace, not append: groups/broadcasts/channels/unsaved rows synced
        # by earlier runs must leave the store, not sit beside the saved book.
        # A transient empty read (fresh link, address book not delivered yet)
        # keeps what is there instead of wiping it — the retry loop fills in.
        count = self.store.replace_contacts(self.account, entries)
        try:
            # The address book is keyed by phone JID while many direct chats
            # arrive under a LID; refresh the alias table as soon as the
            # contacts are in place.
            self.store.import_lid_mappings(self.account, force=True)
        except Exception as exc:  # pragma: no cover - defensive
            self.log.debug("neonize: LID map refresh failed: %s", exc)
        self.contacts_count = count
        self.contacts_syncing = count == 0
        self.log.info("neonize: stored %d saved contacts for %s", count, self.account)
        return count

    # -- app state (contact names) ---------------------------------------
    @staticmethod
    def _is_app_state_hash_error(exc: BaseException) -> bool:
        """True when whatsmeow refused a patch because the local hash drifted.

        The Go client answers ``... mismatching LTHash`` when the app-state
        copy in ``state/neonize/<account>.db`` no longer matches the server (a
        dropped patch, a session that was restored, a phone that stayed
        offline for weeks).  Only that answer is repaired here: a network
        error must be retried by the caller, never "fixed" by asking the
        phone for a snapshot.
        """
        text = str(exc or "").lower()
        return "lthash" in text or "mismatching" in text

    def repair_app_state(self) -> Dict[str, Any]:
        """Re-sync WhatsApp's app state — the source of the contact names.

        whatsmeow applies the server's app-state patches locally, and the
        ``regular_low`` collection is what carries the saved contact names.
        The seller renames a chat on the phone to its internal order id and
        OrderCart resolves that name through the address book, so a local copy
        that can no longer verify (``mismatching LTHash``) means the rename
        never lands and the chat answers ``MISSING`` while the phone shows it.

        Per collection: apply the pending patches; on a hash mismatch discard
        the local copy and download the collection again; when even that
        cannot verify, ask the primary phone for a recovery snapshot
        (``tulir/whatsmeow#858``).  The phone answers asynchronously — and only
        while WhatsApp is open — so :meth:`repair_app_state_async` re-checks
        after a wait.

        Returns ``{"ok", "repaired", "recovery", "errors", "error"}``.
        """
        client = self.client
        if client is None:
            return {
                "ok": False,
                "repaired": [],
                "recovery": [],
                "errors": {"": "not connected"},
                "error": "not connected",
            }
        repaired: List[str] = []
        recovery: List[str] = []
        errors: Dict[str, str] = {}
        for name in APP_STATE_COLLECTIONS:
            if self.stopped.is_set():
                break
            try:
                client.fetch_app_state(name, full_sync=False)
                continue
            except Exception as exc:
                first = exc
            if not self._is_app_state_hash_error(first):
                errors[name] = str(first)
                continue
            try:
                # The pending patches do not verify: throw the local copy
                # away and download the whole collection again.
                client.fetch_app_state(name, full_sync=True)
                repaired.append(name)
                continue
            except Exception as exc:
                second = exc
            if not self._is_app_state_hash_error(second):
                errors[name] = str(second)
                continue
            try:
                # Even a full download cannot verify against the local MACs:
                # only a snapshot built by the phone can replace them.
                client.request_app_state_recovery(name)
                recovery.append(name)
            except Exception as exc:
                errors[name] = str(exc)
        self.app_state_recovery = recovery
        self.app_state_error = "; ".join(
            f"{name}: {message}" for name, message in errors.items()
        )
        self.app_state_ok = not errors and not recovery
        return {
            "ok": self.app_state_ok,
            "repaired": repaired,
            "recovery": recovery,
            "errors": errors,
            "error": self.app_state_error,
        }

    def repair_app_state_async(self) -> None:
        """Repair the app state in the background (never blocks the socket)."""
        with self._app_state_lock:
            if self.app_state_repairing:
                return
            self.app_state_repairing = True

        def _work() -> None:
            repaired = False
            try:
                result = self.repair_app_state()
                repaired = bool(result.get("repaired") or result.get("recovery"))
                if result.get("recovery"):
                    self.log.warning(
                        "neonize: app state for %s does not verify (%s) - asked "
                        "the phone for a recovery snapshot; open WhatsApp on the "
                        "phone so it can answer",
                        self.account, ", ".join(result["recovery"]),
                    )
                    if not self.stopped.is_set():
                        time.sleep(APP_STATE_RECOVERY_WAIT_SECONDS)
                    if not self.stopped.is_set():
                        again = self.repair_app_state()
                        repaired = repaired or bool(again.get("repaired"))
                if self.app_state_ok:
                    self.log.info(
                        "neonize: app state in sync for %s%s",
                        self.account, " (repaired)" if repaired else "",
                    )
                elif self.app_state_error:
                    self.log.warning(
                        "neonize: app state still out of sync for %s: %s",
                        self.account, self.app_state_error,
                    )
                # Contact names come from the app state: refresh the book so a
                # repaired rename lands without another reconnect.
                if repaired and not self.stopped.is_set():
                    try:
                        self.sync_contacts()
                    except Exception as exc:  # pragma: no cover - defensive
                        self.log.warning(
                            "neonize: contact re-sync after app-state repair "
                            "failed: %s", exc,
                        )
            finally:
                with self._app_state_lock:
                    self.app_state_repairing = False

        threading.Thread(
            target=_work, name=f"neonize-appstate-{self.account}", daemon=True
        ).start()

    # -- media -----------------------------------------------------------
    def download(self, proto: bytes) -> bytes:
        """Download one media blob, under the worker semaphore."""
        if not proto:
            raise ValueError("empty message protobuf")
        from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message

        message = Message.FromString(bytes(proto))
        message = unwrap_edited_message(message)
        with self.download_sem:
            return self.client.download_any(message)


def _jid_string(jid: Any) -> str:
    user = str(getattr(jid, "User", "") or "")
    server = str(getattr(jid, "Server", "") or "")
    device = int(getattr(jid, "Device", 0) or 0)
    if device:
        user = f"{user}:{device}"
    if user and server:
        return f"{user}@{server}"
    return user or server


def _is_saved_phone_contact(jid: str, info: Any) -> bool:
    """True only for a *saved* address-book entry whose JID is a phone number.

    ``get_all_contacts()`` returns WhatsApp's full contact store, which is far
    larger than the phone's address book: it also carries every group
    participant, channel subscriber, broadcast recipient and unsaved chat
    partner the account has ever seen.  OrderCart names internal ids against
    *saved* numbers only, so groups (``@g.us``), channels (``@newsletter``),
    broadcasts (``@broadcast``), status (``@status``), LID aliases (``@lid``),
    non-numeric JIDs and unnamed entries are all dropped here.
    """
    if not jid or "@" not in jid:
        return False
    user, server = jid.rsplit("@", 1)
    if server != "s.whatsapp.net":
        return False
    if not user.lstrip("+").isdigit():
        return False
    name = str(getattr(info, "FullName", "") or "").strip()
    first = str(getattr(info, "FirstName", "") or "").strip()
    return bool(name or first)


# ---------------------------------------------------------------------------
# Registries (one store + one session per account, process-wide)
# ---------------------------------------------------------------------------

_STORES: Dict[str, NeonizeStore] = {}
_STORE_LOCK = threading.RLock()
_SESSIONS: Dict[Tuple[str, str], NeonizeSession] = {}
_SESSION_LOCK = threading.RLock()
#: Accounts whose paired-device file is being removed.  A QR poll or a status
#: read must not recreate a session while the Go client is being torn down —
#: that new handle is exactly what makes Windows refuse to unlink the .db.
_REMOVING: set = set()

#: Called when a QR pairing completes.  main_web wires this to
#: ``onWhatsAppLinked(name)`` so the modal closes on the transport event,
#: not after the next polling tick.
_LINKED_LISTENER: Optional[Callable[[str], None]] = None
_LINKED_LOCK = threading.RLock()


def set_linked_listener(listener: Optional[Callable[[str], None]]) -> None:
    """Register the process-wide pair-complete callback (or clear it)."""
    global _LINKED_LISTENER
    with _LINKED_LOCK:
        _LINKED_LISTENER = listener


def _fire_linked(account: str) -> None:
    """Tell the UI that one account finished pairing."""
    with _LINKED_LOCK:
        listener = _LINKED_LISTENER
    if listener is None:
        return
    try:
        listener(str(account or ""))
    except Exception as exc:  # pragma: no cover - UI bridge is best effort
        logger.warning("neonize: linked listener failed for %s: %s", account, exc)


def get_store(state_dir: str = "state", log: Optional[logging.Logger] = None) -> NeonizeStore:
    """The shared :class:`NeonizeStore` for one ``state/`` directory."""
    key = os.path.abspath(str(state_dir or "state"))
    with _STORE_LOCK:
        store = _STORES.get(key)
        if store is None:
            store = NeonizeStore(key, log=log)
            _STORES[key] = store
        return store


def get_session(
    account: str,
    state_dir: str = "state",
    log: Optional[logging.Logger] = None,
    download_workers: int = 4,
    store: Optional[NeonizeStore] = None,
) -> NeonizeSession:
    """The shared :class:`NeonizeSession` for one account."""
    account_key = str(account or "default")
    key = (os.path.abspath(str(state_dir or "state")), account_key)
    with _SESSION_LOCK:
        if account_key in _REMOVING:
            raise RuntimeError(
                f"WhatsApp account {account_key!r} is being removed; "
                "add it again after the removal finishes"
            )
        session = _SESSIONS.get(key)
        if session is None:
            # A deferred removal (Windows kept the SQLite file open) must not be
            # undone by a status poll opening the stale database again.
            if session_is_pending_deletion(key[0], account_key):
                raise RuntimeError(
                    f"WhatsApp account {account_key!r} is still being removed; "
                    "restart OrderCart and add it again"
                )
            session = NeonizeSession(
                account_key,
                state_dir=key[0],
                store=store if store is not None else get_store(key[0], log),
                log=log,
                download_workers=download_workers,
            )
            _SESSIONS[key] = session
        return session


def contacts_syncing_flag(account: str, state_dir: str = "state") -> bool:
    """True when the live session is still waiting for its address book.

    Reads only the in-memory flag (no session is created for an account that
    has never connected), so the account list can show a "contacts syncing"
    pill without the cost of a full session on every poll.
    """
    key = (os.path.abspath(str(state_dir or "state")), str(account or "default"))
    with _SESSION_LOCK:
        session = _SESSIONS.get(key)
    return bool(
        session is not None and getattr(session, "contacts_syncing", False)
    )


def drop_session_with_status(
    account: str,
    state_dir: str = "state",
    log: Optional[logging.Logger] = None,
) -> Tuple[Optional[NeonizeSession], bool]:
    """Stop one session and report whether the phone was logged out.

    Returns ``(session, logout_ok)``.  A missing registry entry is
    ``(None, True)``: there was nothing to log out.  An offline phone or a
    stale socket makes ``logout_ok`` false; the caller may still delete the
    local files, but must tell the seller to unlink the device manually.
    """
    account_key = str(account or "default")
    key = (os.path.abspath(str(state_dir or "state")), account_key)
    with _SESSION_LOCK:
        _REMOVING.add(account_key)
        session = _SESSIONS.pop(key, None)
    if session is None:
        return None, True
    logout_ok = True
    client = session.client
    if client is not None and session.logged_in.is_set():
        try:
            result = client.logout()
            if result is False:
                logout_ok = False
                (log or logger).warning(
                    "neonize: logout returned False for %s; the device may "
                    "still be linked on the phone", account_key,
                )
        except Exception as exc:  # a stale socket must not block the removal
            logout_ok = False
            (log or logger).warning(
                "neonize: could not log out %s before removing it: %s",
                account_key, exc,
            )
    try:
        session.stop(timeout=8.0)
    except Exception as exc:  # pragma: no cover - best effort
        (log or logger).warning(
            "neonize: could not stop %s while removing it: %s",
            account_key, exc,
        )
    return session, logout_ok


def finish_session_removal(account: str, state_dir: str = "state") -> None:
    """Allow this account to be created again once its files are handled."""
    account_key = str(account or "default")
    with _SESSION_LOCK:
        _REMOVING.discard(account_key)


def drop_session(
    account: str,
    state_dir: str = "state",
    log: Optional[logging.Logger] = None,
) -> Optional[NeonizeSession]:
    """Stop one session and forget it in the process-wide registry.

    Used by **Remove account**: a linked session is logged out first so the
    phone drops this device, then the worker thread is stopped.  The caller
    owns the stored rows and the paired-device file.
    """
    try:
        session, _logout_ok = drop_session_with_status(account, state_dir, log)
        return session
    finally:
        finish_session_removal(account, state_dir)


def _remove_with_retry(
    path: str, log: Optional[logging.Logger] = None, attempts: int = 6
) -> bool:
    """Delete a file Windows may still have open (the Go client is lazy)."""
    for attempt in range(attempts):
        try:
            os.remove(path)
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            if attempt >= attempts - 1:
                (log or logger).warning("neonize: could not delete %s: %s", path, exc)
                return False
            time.sleep(0.25)
    return False


def close_all() -> None:
    """Stop every session and close the stores (used on process exit)."""
    with _SESSION_LOCK:
        sessions = list(_SESSIONS.values())
        _SESSIONS.clear()
    for session in sessions:
        try:
            session.stop(timeout=5.0)
        except Exception:
            pass
    with _STORE_LOCK:
        stores = list(_STORES.values())
        _STORES.clear()
    for store in stores:
        try:
            store.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Client adapter (the orchestrator / GUI contract)
# ---------------------------------------------------------------------------

class NeonizeClient:
    """``neonize``-backed drop-in for :class:`WhatsAppAPIClient`.

    The orchestrator only ever sees WAHA-shaped dicts; everything here reads
    the fast local SQLite store.
    """

    provider = "neonize"

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        session_name: Optional[str] = None,
        state_dir: str = "state",
        log: Optional[logging.Logger] = None,
        store: Optional[NeonizeStore] = None,
    ):
        config = config or {}
        api_cfg = config.get("whatsapp_api", {}) or {}
        self.config = config
        self.session_name = str(session_name or api_cfg.get("session_name") or "default")
        self.state_dir = os.path.abspath(str(state_dir or "state"))
        self.log = log or logger
        processing = config.get("processing", {}) or {}
        try:
            workers = int(processing.get("ocr_workers") or 4)
        except (TypeError, ValueError):
            workers = 4
        self.store = store if store is not None else get_store(self.state_dir, self.log)
        self.session = get_session(
            self.session_name, self.state_dir, self.log,
            download_workers=workers, store=self.store,
        )
        #: Kept for API parity with ``WhatsAppAPIClient``.
        self.chat_name_overrides: Dict[str, str] = {}
        self.base_url = str(api_cfg.get("base_url") or "")
        self._ensured = False
        #: One on-demand address-book refresh per run (see ``get_chat_by_name``).
        self._resynced_this_run = False
        self._resync_lock = threading.Lock()

    # -- construction ----------------------------------------------------
    @classmethod
    def from_config(
        cls,
        config: Dict[str, Any],
        session_name: Optional[str] = None,
        state_dir: str = "state",
        log: Optional[logging.Logger] = None,
    ) -> "NeonizeClient":
        return cls(config, session_name=session_name, state_dir=state_dir, log=log)

    # -- connection ------------------------------------------------------
    def ensure_connected(
        self,
        timeout: float = CONNECT_WAIT_SECONDS,
        require_login: bool = True,
        wait_history: bool = True,
    ) -> None:
        """Make sure the account is paired and its history is in the store.

        Raises :class:`WhatsAppAPIError` when the account cannot be reached,
        so the orchestrator records a transient/API failure instead of
        silently treating every chat as MISSING.
        """
        self.session.start()
        if not self.session.wait_connected(timeout):
            status = self.session.status or "DISCONNECTED"
            raise WhatsAppAPIError(
                f"WhatsApp engine did not answer for account "
                f"{self.session_name!r} (status={status})"
            )
        if require_login and not self.session.wait_logged_in(timeout):
            raise WhatsAppAPIError(
                f"WhatsApp account {self.session_name!r} is not linked yet "
                "(scan the QR code in Settings → Accounts)"
            )
        # The address book is what the internal ids are matched against; give
        # it a moment to land before the first chat lookup.
        if not self.session.contacts_done.wait(timeout=15.0):
            self.log.warning(
                "neonize: contact sync for %s did not finish in time",
                self.session_name,
            )
        if wait_history:
            if self.store.has_history(self.session_name):
                # Already populated by an earlier run: a short grace period
                # catches a fresh push without paying the full sync wait.
                self.session.wait_history(8.0)
            else:
                self.session.wait_history(HISTORY_WAIT_SECONDS)
        self._ensured = True

    def close(self) -> None:
        """Kept for API parity — the shared session stays paired/alive.

        Stopping the transport after every run would throw away the warm
        socket and make the next run pay the login handshake again.
        """
        return None

    # -- chats -----------------------------------------------------------
    def get_all_chats(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        if force_refresh:
            # A manual refresh must pull the live address book first, otherwise
            # it just re-reads the same stale store and looks useless.
            self._refresh_contacts(
                "chat-list refresh", timeout=CONTACT_REFRESH_TIMEOUT_SECONDS
            )
        return self.store.list_chats(self.session_name, include_groups=False)

    def _refresh_contacts(self, reason: str, timeout: float = 0.0) -> int:
        """Copy WhatsApp's live saved-contact book into the store (best-effort).

        ``timeout`` bounds the call: the sync runs on a daemon thread and is
        abandoned when it overruns, so a stalled socket can never freeze a run
        (the caller then uses the stored book as-is).
        """
        sync = getattr(self.session, "sync_contacts", None)
        if not callable(sync):
            return 0
        if timeout and timeout > 0:
            box: Dict[str, int] = {"count": 0}

            def _work() -> None:
                try:
                    box["count"] = int(sync() or 0)
                except Exception as exc:  # pragma: no cover - defensive
                    self.log.debug("neonize: %s failed: %s", reason, exc)

            worker = threading.Thread(
                target=_work, name="neonize-contact-refresh", daemon=True
            )
            worker.start()
            worker.join(timeout)
            if worker.is_alive():
                self.log.warning(
                    "neonize: %s exceeded %.1fs - continuing without it",
                    reason, timeout,
                )
                return 0
            return int(box["count"])
        try:
            return int(sync() or 0)
        except Exception as exc:  # pragma: no cover - defensive
            self.log.debug("neonize: %s failed: %s", reason, exc)
        return 0

    def get_chat_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        """Resolve an internal id against the local chat/contact store.

        A contact the seller saved or renamed **after** the connect-time sync
        (or moments before this run) is not in the per-run index yet, so its
        chat used to answer ``MISSING`` until the app reconnected.  On a miss
        the live address book is pulled once per run and the index rebuilt, then
        the lookup is retried.
        """
        if not self._ensured:
            try:
                self.ensure_connected(wait_history=False)
            except WhatsAppAPIError:
                raise
        found = self.store.find_chat(self.session_name, str(name))
        if found is None and not self._resynced_this_run:
            with self._resync_lock:
                if not self._resynced_this_run:
                    self._resynced_this_run = True
                    try:
                        self._refresh_contacts(
                            "on-demand contact refresh",
                            timeout=CONTACT_REFRESH_TIMEOUT_SECONDS,
                        )
                        self.store.prepare_chat_lookup(self.session_name)
                    except Exception as exc:  # pragma: no cover - defensive
                        self.log.debug(
                            "neonize: on-demand index rebuild failed: %s", exc
                        )
            found = self.store.find_chat(self.session_name, str(name))
        return found

    def describe_lookup(self, name: str) -> Dict[str, Any]:
        """One `MISSING` hint's evidence (counts + near names), never fatal."""
        try:
            return self.store.describe_lookup(self.session_name, str(name))
        except Exception as exc:  # pragma: no cover - diagnostics only
            self.log.warning("neonize: lookup diagnosis failed: %s", exc)
            return {}

    def prepare_chat_lookup(self) -> int:
        """Build the per-run chat/name index once, before the workers start.

        The store used to rebuild the chat list and run a ``lid_map`` query for
        every chat on **each** internal id (~17 s on a 5,000-chat account).
        One snapshot answers every id in milliseconds, and because it is
        immutable the four scan workers can read it concurrently without the
        orchestrator's old lookup lock.
        """
        if not self._ensured:
            # First run of this client.  A brand-new or re-linked store is still
            # receiving its history sync; reading it now makes every chat look
            # empty ("0 messages").  Wait for that sync once.  A warm store is
            # never made to sit through the grace period.
            try:
                fresh = not self.store.has_history(self.session_name)
            except Exception:  # pragma: no cover - defensive
                fresh = False
            self.ensure_connected(wait_history=fresh)
        # Refresh the address book **before** the snapshot: a contact the seller
        # saved or renamed after the connect-time sync (or a minute ago on the
        # phone) is otherwise absent and its chat answers MISSING for the whole
        # run.  Best-effort — a failure keeps the stored book.
        self._refresh_contacts(
            "pre-run contact refresh", timeout=CONTACT_REFRESH_TIMEOUT_SECONDS
        )
        self._resynced_this_run = False
        return len(self.store.prepare_chat_lookup(self.session_name).chats)

    def clear_chat_lookup(self) -> None:
        """Release the per-run snapshot when the run finishes."""
        self.store.clear_chat_lookup(self.session_name)

    def get_contact_by_id(self, chat_id: str) -> Optional[Dict[str, Any]]:
        return self.store.get_contact(self.session_name, chat_id) or None

    def get_all_contacts(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        return self._all_contacts()

    def _all_contacts(self) -> List[Dict[str, Any]]:
        with self.store._lock:
            rows = self.store._all_contacts_locked(self.session_name)
        return [dict(r) for r in rows]

    def repair_app_state(self) -> Dict[str, Any]:
        """Re-sync WhatsApp's app state (the source of the contact names).

        A chat the seller renamed on the phone only reaches this store through
        the app state, so a refused patch is why an internal id answers
        ``MISSING``.  Returns the session's repair report.
        """
        return self.session.repair_app_state()

    # -- messages --------------------------------------------------------
    def get_messages(
        self,
        chat_id: str,
        limit: int = 10,
        download_media: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        if not self._ensured:
            self.ensure_connected(wait_history=False)
        return self.store.get_messages(
            self.session_name, str(chat_id), int(limit or 50)
        )

    def download_media(self, msg: Dict[str, Any]) -> bytes:
        """Fetch one image through neonize, bounded by the worker semaphore.

        The message id is the key: the serialized protobuf was captured when
        the message arrived, so the download needs neither WAHA nor a second
        metadata round-trip.
        """
        if not isinstance(msg, dict):
            raise WhatsAppAPIError("download_media expects the full message dict")
        # The socket can drop mid-run (a network blip, or the phone closing
        # the session).  The run's initial ensure_connected already ran, so a
        # download must re-establish a dead client here instead of hitting a
        # nil Go pointer ("client is nil") on every remaining chat.  A session
        # object that does not expose the socket flags (a test fake) is
        # assumed connected.
        connected = getattr(self.session, "connected", None)
        logged_in = getattr(self.session, "logged_in", None)
        socket_down = (
            (connected is not None and not connected.is_set())
            or (logged_in is not None and not logged_in.is_set())
        )
        if socket_down:
            self.ensure_connected(wait_history=False)
        message_id = msg.get("id")
        if isinstance(message_id, dict):
            message_id = message_id.get("id")
        message_id = str(message_id or "")
        chat_id = str(msg.get("chatId") or msg.get("remoteJid") or "")
        if not message_id:
            raise WhatsAppAPIError("message has no id to download")
        proto = self.store.get_proto(self.session_name, chat_id, message_id)
        if not proto:
            # Fall back to a scan by id: a quoted image lives under its stanza
            # id in the same chat, but be defensive about the chat column.
            proto = self._find_proto_any_chat(message_id)
        if not proto:
            raise WhatsAppAPIError(f"no stored message protobuf for {message_id}")
        return self.session.download(proto)

    def _find_proto_any_chat(self, message_id: str) -> bytes:
        with self.store._lock:
            row = self.store._messages.execute(
                "SELECT proto FROM messages WHERE account=? AND message_id=? LIMIT 1",
                (self.session_name, message_id),
            ).fetchone()
        if row is None:
            return b""
        return bytes(row["proto"] or b"")

    # -- session helpers (GUI / account manager) -------------------------
    def list_sessions(self, retries: Optional[int] = None) -> List[Dict[str, Any]]:
        """Known accounts: the configured list plus anything in the store."""
        accounts = self._configured_account_names()
        seen = set()
        sessions: List[Dict[str, Any]] = []
        for name in accounts:
            seen.add(name)
            info = self.store.get_account(name)
            sessions.append({
                "name": name,
                "status": str(info.get("status") or "DISCONNECTED"),
                "me": str(info.get("push_name") or ""),
                "known": bool(info),
            })
        for info in self.store.list_accounts():
            name = str(info.get("account") or "")
            if not name or name in seen:
                continue
            seen.add(name)
            sessions.append({
                "name": name,
                "status": str(info.get("status") or "DISCONNECTED"),
                "me": str(info.get("push_name") or ""),
                "known": True,
            })
        return sessions

    def list_sessions_checked(
        self, retries: Optional[int] = None
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        try:
            sessions = self.list_sessions(retries=retries)
            return True, sessions
        except Exception as exc:  # pragma: no cover - defensive
            self.log.warning("could not read the neonize sessions: %s", exc)
            return False, []

    def get_session(self, name: str) -> Optional[Dict[str, Any]]:
        for item in self.list_sessions():
            if str(item.get("name")) == str(name):
                return item
        return None

    def _configured_account_names(self) -> List[str]:
        api_cfg = self.config.get("whatsapp_api", {}) or {}
        raw = api_cfg.get("accounts")
        names: List[str] = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    name = item.strip()
                elif isinstance(item, dict):
                    name = str(item.get("name") or "").strip()
                else:
                    name = ""
                if name and name not in names:
                    names.append(name)
        if not names and not isinstance(raw, list):
            legacy = str(api_cfg.get("session_name") or "default").strip() or "default"
            names.append(legacy)
        return names

    def create_session(self, name: str) -> bool:
        """Create/pair a new account (a fresh QR is produced on connect)."""
        from neonize.client import NewClient  # noqa: F401 - import check

        name = str(name or "").strip()
        if not name:
            return False
        session = get_session(
            name, self.state_dir, self.log,
            download_workers=self.session.download_workers, store=self.store,
        )
        # A database with no stored device pairs with a fresh QR automatically;
        # one that already holds a session simply reconnects.
        session.start()
        self.store.upsert_account(
            name,
            status="WORKING" if session.logged_in.is_set() else "SCAN_QR_CODE",
        )
        return True

    def start_session(self, name: str) -> bool:
        """(Re)connect an account — parity with the WAHA client."""
        session = get_session(
            str(name or "").strip() or self.session_name,
            self.state_dir, self.log,
            download_workers=self.session.download_workers, store=self.store,
        )
        session.start()
        return True

    def restart_session(self, name: str) -> bool:
        """Reconnect an account (a QR reappears when it is not linked)."""
        session = get_session(
            name, self.state_dir, self.log,
            download_workers=self.session.download_workers, store=self.store,
        )
        session.stop(timeout=5.0)
        session.start()
        return True

    def delete_session_result(self, name: str) -> Dict[str, Any]:
        """Remove one account for good and always release the removal guard."""
        try:
            return self._delete_session_result(name)
        finally:
            finish_session_removal(str(name or "").strip() or "default", self.state_dir)

    def _delete_session_result(self, name: str) -> Dict[str, Any]:
        """Remove one account for good, reporting partial failures.

        The live socket is logged out and stopped, the local history rows are
        deleted from the store and the paired-device database (``.db``,
        ``-wal`` and ``-shm``) is removed.  The configured account list is
        changed **only after** those steps succeed, so a locked database cannot
        make the app forget an account that is still on disk.

        ``ok`` is false when the database could not be deleted.  An offline
        phone is not fatal — the local files can still go — but the result
        carries ``logout_failed: True`` so the UI can tell the seller to unlink
        the device on the phone.
        """
        account = str(name or "").strip()
        if not account:
            return {"ok": False, "error": "no account given", "logout_failed": False}

        _session, logout_ok = drop_session_with_status(
            account, self.state_dir, self.log
        )
        logout_failed = not logout_ok

        db_path = neonize_db_path(self.state_dir, account)
        failed: List[str] = []
        for suffix in ("", "-wal", "-shm"):
            if not _remove_with_retry(db_path + suffix, self.log):
                failed.append(db_path + suffix)
        deferred = False
        if failed:
            # The Go client has no public close call, so a live session can
            # keep the SQLite file open for the rest of the process.  Do not
            # leave a half-removed account: journal the files and finish the
            # unlink on the next start, before any session opens them again.
            deferred = queue_session_file_deletions(self.state_dir, failed, self.log)
            if not deferred:
                return {
                    "ok": False,
                    "error": (
                        "could not delete the local WhatsApp session database "
                        f"({', '.join(os.path.basename(p) for p in failed)}) "
                        "and could not schedule it for the next start; close "
                        "OrderCart and try removing the account again"
                    ),
                    "logout_failed": logout_failed,
                    "store_cleared": False,
                }

        store_cleared = False
        try:
            store_cleared = bool(self.store.delete_account(account))
        except Exception as exc:  # pragma: no cover - defensive
            self.log.warning("neonize: could not clear %s: %s", account, exc)
            return {
                "ok": False,
                "error": f"could not clear the local store for {account!r}: {exc}",
                "logout_failed": logout_failed,
                "store_cleared": False,
                "deferred_deletion": deferred,
            }

        # Keep this client's own snapshot in step as well; the caller persists
        # the same change to config.yaml.  Without this, list_sessions() would
        # resurrect a configured account whose store row is already gone.
        api_cfg = self.config.setdefault("whatsapp_api", {})
        raw = api_cfg.get("accounts")
        if isinstance(raw, list):
            kept = []
            for item in raw:
                if isinstance(item, str):
                    item_name = item.strip()
                elif isinstance(item, dict):
                    item_name = str(item.get("name") or "").strip()
                else:
                    item_name = ""
                if item_name != account:
                    kept.append(item)
            api_cfg["accounts"] = kept
        if str(api_cfg.get("session_name") or "").strip() == account:
            api_cfg["session_name"] = "default"

        warnings: List[str] = []
        if logout_failed:
            warnings.append(
                "the local session was removed, but WhatsApp logout failed - "
                "unlink this device on the phone"
            )
        if deferred:
            warnings.append(
                "the WhatsApp session database is still open in this process; "
                "it will be deleted automatically the next time OrderCart starts"
            )
        warning = " · ".join(warnings)
        if warning:
            self.log.warning("neonize: %s: %s", account, warning)
        self.log.info("neonize: removed account %s", account)
        return {
            "ok": True,
            "logout_failed": logout_failed,
            "warning": warning,
            "store_cleared": store_cleared,
            "deferred_deletion": deferred,
        }

    def delete_session(self, name: str) -> bool:
        """Remove one account for good; false when local deletion failed.

        See :meth:`delete_session_result` for the structured form the account
        screen uses (including the offline-logout warning).
        """
        return bool(self.delete_session_result(name).get("ok"))

    def check_connection(self) -> Optional[str]:
        """``None`` when at least the configured account is linked."""
        sessions = self.list_sessions()
        if not sessions:
            return "no WhatsApp account configured"
        for item in sessions:
            if str(item.get("status")) == "WORKING":
                return None
        return "no linked WhatsApp account — scan the QR code in Settings"

    def ping(self) -> bool:
        return self.check_connection() is None

    # -- diagnostics -----------------------------------------------------
    def stats(self) -> Dict[str, int]:
        return {
            "chats": len(self.store.list_chats(self.session_name)),
            "contacts": len(self._all_contacts()),
        }


# ---------------------------------------------------------------------------
# WAHA-compatible exceptions (the orchestrator imports these from api_client)
# ---------------------------------------------------------------------------

try:
    from whatsapp.api_client import ChatNotFoundError, WhatsAppAPIError
except ImportError:  # pragma: no cover - standalone import
    class WhatsAppAPIError(Exception):
        pass

    class ChatNotFoundError(WhatsAppAPIError):
        pass


# ---------------------------------------------------------------------------
# QR rendering
# ---------------------------------------------------------------------------

def qr_png_data_url(payload: bytes, scale: int = 8) -> Optional[str]:
    """Render a neonize pairing payload as a PNG ``data:`` URL.

    neonize hands over the pairing reference (a ``https://wa.me/...`` URL);
    ``segno`` (already a neonize dependency) draws the code.
    """
    if not payload:
        return None
    try:
        import segno

        text = payload.decode("utf-8", "ignore") if isinstance(payload, bytes) else str(payload)
        qr = segno.make_qr(text, error="m")
        # segno 1.6 renders straight to a data URL (``png`` was removed).
        return qr.png_data_uri(scale=scale, border=2)
    except Exception as exc:  # pragma: no cover - rendering fallback
        logger.warning("could not render the QR code: %s", exc)
        return None
