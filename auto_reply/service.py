"""Runtime glue between neonize messages and the auto-reply brain.

Design rules (see README.md)
---------------------------
1. The neonize event callback does *almost nothing*.  It classifies the chat,
   reads the text and submits a worker.  OCR and network sends never run on the
   Go callback thread.
2. Replies are scheduled with a random human-like delay and a thread; the
   listener keeps receiving messages while we wait.
3. The service never touches extraction state.  It only writes its own
   ``AutoReplyStore`` rows *after* a message was actually sent.
4. Everything slow or external (image bytes, OCR, sending, sleeping, random) is
   injectable so tests never need a phone, Lens, or wall-clock time.
"""

from __future__ import annotations

import os
import random
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .brain import ASK, CONFIRM, HOLD, Decision, decide
from .scope import SELF, classify_chat, is_allowed
from .settings import AutoReplySettings

#: Send this to yourself in the linked WhatsApp to see the real reply without
#: needing a second phone.  Only works while auto reply is enabled and running.
SELF_TEST_TRIGGER = "test auto reply"


class DefaultSender:
    """Send through a live neonize client."""

    def __init__(self, client: Any):
        self.client = client

    def send_text(self, jid: str, text: str) -> None:
        self.client.send_message(jid, text)

    def send_image(self, jid: str, path: str, caption: str = "") -> None:
        self.client.send_image(jid, path, caption=caption or None)


class AutoReplyService:
    def __init__(
        self,
        account: str,
        session: Any,
        config: Any = None,
        settings: AutoReplySettings | None = None,
        store: Any = None,
        detector: Any = None,
        sender: Any = None,
        intent_matcher: Any = None,
        embedder: Any = None,
        image_fetcher: Optional[Callable[[Any], List[bytes]]] = None,
        delay_func: Optional[Callable[[AutoReplySettings], float]] = None,
        sleep_func: Optional[Callable[[float], None]] = None,
        logger: Any = None,
    ):
        self.account = str(account or "default")
        self.session = session
        self.config = config or {}
        self.settings = settings or AutoReplySettings.from_config(self.config)
        self.log = logger
        self.store = store
        self.detector = detector
        self.sender = sender
        self.image_fetcher = image_fetcher or self._default_images
        self.delay_func = delay_func or self.choose_delay
        self.sleep_func = sleep_func or time.sleep
        self._started = False
        self._lock = threading.RLock()
        self.pending = 0
        self.last_error = ""
        self.replies_sent = 0
        #: chat_jid -> Event that cancels a pending "ask for screenshot" timer.
        self._ask_timers: Dict[str, threading.Event] = {}
        #: chat_jid -> Event that cancels a pending SECOND-template reminder.
        self._remind_timers: Dict[str, threading.Event] = {}
        #: worker thread -> Event that cancels its delayed / inter-message wait.
        self._send_tasks: Dict[threading.Thread, threading.Event] = {}
        self._ask_rearms: Dict[str, int] = {}
        #: chat_jid -> monotonic time of the last ask actually scheduled.
        self._last_ask_at: Dict[str, float] = {}
        #: chat_jid -> lock that serialises the workers of one chat.
        self._chat_locks: Dict[str, threading.Lock] = {}
        self._chat_locks_guard = threading.Lock()
        #: WhatsApp message id -> seen at, so a duplicate dispatch is ignored.
        self._seen_ids: Dict[str, float] = {}
        #: chat_jid -> True when its stored history already carries an order id.
        self._history_orders: Dict[str, bool] = {}
        #: chat_jids whose confirmation is reserved (one confirmation per chat,
        #: reserved at decision time and released when the send has gone out).
        self._confirm_claims: set = set()
        #: How many stored customer pictures are read while looking for that id.
        self._HISTORY_IMAGE_LIMIT = 4
        #: How many stored messages the history check walks.
        self._HISTORY_MESSAGES = 40
        #: How many fresh windows a chat gets before the ask is sent anyway.
        self._MAX_ASK_REARMS = 2
        if self.store is None:
            from .store import AutoReplyStore

            root = str(getattr(session, "state_dir", "state") or "state")
            self.store = AutoReplyStore(
                os.path.join(root, "auto_reply.db"), logger=self.log
            )
        if self.detector is None:
            from .detector import OrderIdDetector

            self.detector = OrderIdDetector(
                self.config,
                temp_dir=os.path.join(
                    str(getattr(session, "state_dir", "state") or "state"),
                    ".auto_reply",
                ),
                logger=self.log,
            )
        self.intent_matcher = intent_matcher
        if self.intent_matcher is None and bool(
            getattr(self.settings, "intent_enabled", False)
        ):
            from .intent import IntentMatcher

            self.intent_matcher = IntentMatcher(
                embedder=embedder,
                threshold=float(
                    getattr(self.settings, "intent_threshold", 0.55)
                ),
            )

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self.session.add_message_listener(self.handle_message)
            self._started = True
        self._info("auto reply started for account %s", self.account)

    def stop(self) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
            for event in list(self._ask_timers.values()):
                event.set()
            self._ask_timers.clear()
            for event in list(self._remind_timers.values()):
                event.set()
            self._remind_timers.clear()
            # Wake every delayed send immediately; its worker checks the event
            # and _started again before touching the WhatsApp client.
            for event in list(self._send_tasks.values()):
                event.set()
            self._send_tasks.clear()
            try:
                self.session.remove_message_listener(self.handle_message)
            except Exception:
                pass
        self._info("auto reply stopped for account %s", self.account)

    def update_settings(self, settings: AutoReplySettings) -> None:
        """Swap in freshly saved settings without detaching the listener.

        The seller can edit templates while the bot is listening; without this
        the service kept the snapshot it was built with, so a Save looked
        applied while the old text was still sent.
        """
        with self._lock:
            self.settings = settings

    # -- incoming messages ----------------------------------------------
    def handle_message(self, client: Any, event: Any) -> None:
        """Called on the neonize callback thread — must return immediately."""
        if not self.settings.enabled:
            return
        try:
            info = getattr(event, "Info", None)
            source = getattr(info, "MessageSource", None) if info is not None else None
            if source is None:
                return
            chat_jid = _jid(getattr(source, "Chat", None))
            message_id = str(getattr(info, "ID", "") or "")
            if message_id and not self._claim_message(message_id):
                return
            from_me = bool(getattr(source, "IsFromMe", False))
            contact = self._contact_name(chat_jid)
            scope = classify_chat(
                chat_jid, contact, getattr(self.session, "jid", ""), from_me
            )
            text = _message_text(event)
            # Self-test: message yourself the exact trigger and get the real
            # first-message template back (plus the example image, if set).
            # Never recorded as a customer reply — it is only a preview.
            if (
                scope == SELF
                and text.strip().lower() == SELF_TEST_TRIGGER
            ):
                self._schedule_test(client, chat_jid)
                return
            if not is_allowed(scope, self.settings):
                return
            has_media = _message_has_media(event)
            if not text and not has_media:
                return
            threading.Thread(
                target=self._work,
                args=(client, chat_jid, text, has_media, event, contact),
                name="auto-reply-%s" % self.account,
                daemon=True,
            ).start()
        except Exception as exc:  # never let the bot break message storage
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            self._warn("auto reply message handler failed: %s", exc)

    def _chat_lock(self, chat_jid: str) -> threading.Lock:
        with self._chat_locks_guard:
            lock = self._chat_locks.get(chat_jid)
            if lock is None:
                lock = threading.Lock()
                self._chat_locks[chat_jid] = lock
            return lock

    def _claim_message(self, message_id: str) -> bool:
        with self._lock:
            if message_id in self._seen_ids:
                return False
            self._seen_ids[message_id] = time.time()
            if len(self._seen_ids) > 2000:
                for key in list(self._seen_ids)[:1000]:
                    self._seen_ids.pop(key, None)
            return True

    def _work(
        self, client: Any, chat_jid: str, text: str, has_media: bool,
        event: Any, contact: str,
    ) -> None:
        if not self._started or not self.settings.enabled:
            return
        with self._chat_lock(chat_jid):
            self._work_locked(client, chat_jid, text, has_media, event, contact)

    def _work_locked(
        self, client: Any, chat_jid: str, text: str, has_media: bool,
        event: Any, contact: str,
    ) -> None:
        if not self._started or not self.settings.enabled:
            return
        try:
            # Any new message cancels the pending ask AND the pending
            # second-template reminder while we inspect it.  This is what
            # protects the "order screenshot in the last 10 sec" case: both
            # timers are gone before the OCR even starts.
            self._cancel_ask(chat_jid)
            self._cancel_reminder(chat_jid)
            state = self.store.get(self.account, chat_jid) if self.store else {}
            images: List[bytes] = []
            intent = None
            if self.intent_matcher is not None and text:
                intent = self.intent_matcher.match(text)
            # Typed digits are recorded separately: they must lead to a reject,
            # never to a confirmation.  Only image OCR can confirm an order.
            typed_id = self.detector.text_has_id(text)
            has_id = False
            order_id = ""
            ocr_failed = False
            #: Every distinct order id seen for this chat so far (this message
            #: plus everything the store already recorded).
            all_order_ids: List[str] = []
            # A recognised non-ask intent (price / delivery / thanks / sent-it)
            # is answered directly — but ONLY for text.  A picture with such a
            # caption ("bhej diya", "done") is still the order screenshot: the
            # OCR must run, or the id / frame confirmation is missed and the
            # customer gets a generic ack instead.
            direct_intent = bool(
                intent is not None and intent.intent and intent.action != "ask"
                and not has_media
            )
            if not has_id and has_media and not direct_intent:
                images = self.image_fetcher(event)
                for data in images:
                    found, ok = self._image_id(data)
                    if not ok:
                        ocr_failed = True
                        continue
                    if found:
                        has_id = True
                        order_id = found
                        if found not in all_order_ids:
                            all_order_ids.append(found)
                if images:
                    preview = " ".join(
                        str(getattr(self.detector, "last_text", "") or "").split()
                    )[:160]
                    self._info(
                        "auto reply OCR for %s: %d image(s), id=%s, text=%r",
                        chat_jid, len(images), order_id or "none", preview,
                    )
            all_order_ids = self._remember_order_ids(chat_jid, all_order_ids)
            if ocr_failed and not has_id:
                self._warn(
                    "auto reply OCR failed for %s - not asking for an id we "
                    "could not read", chat_jid,
                )
                return
            if has_media and not images and not direct_intent:
                self._warn(
                    "auto reply media for %s could not be downloaded - not "
                    "asking for an id we could not read", chat_jid,
                )
                return
            is_frame_photo = bool(images) and not has_id
            if is_frame_photo and self.store is not None:
                try:
                    self.store.mark_frame(self.account, chat_jid)
                    state = self.store.get(self.account, chat_jid)
                except Exception as exc:
                    self._warn("auto reply frame photo mark failed: %s", exc)
            decision = decide(
                scope_allowed=True,
                has_id=has_id,
                has_media=has_media or bool(images),
                order_id=order_id,
                state=state,
                settings=self.settings,
                customer=contact,
                intent=intent,
                has_text=bool(text),
                typed_id=typed_id,
                is_frame_photo=is_frame_photo,
                claim_confirmation=lambda oid: self._claim_confirmation(chat_jid, oid),
                order_ids=all_order_ids,
            )
            if decision.action == "none":
                self._info("no reply for %s (%s)", chat_jid, decision.reason)
                return
            if decision.action == HOLD:
                self._hold_pending(chat_jid, decision)
                # The id is on file and the frame photo is still missing: no
                # nag (that would be asking for what they already sent), but
                # arm the second template anyway — if the photo never arrives
                # the customer gets one polite nudge after the window.
                self._cancel_reminder(chat_jid)
                self._arm_reminder(client, chat_jid)
                return
            if decision.action == ASK:
                if self._history_has_order(chat_jid):
                    self._info(
                        "no ask for %s - the chat already carries an order id",
                        chat_jid,
                    )
                    return
                # A NEW message that still carries no id resets the reminder
                # clock: the 2-minute window is measured from the last
                # unanswered message, not from the first ask.
                self._cancel_reminder(chat_jid)
                # No id in this message: start (or refresh) the wait window
                # instead of replying now.
                self._arm_ask(client, chat_jid, bool(images) or has_media)
                return
            if decision.action == "reject":
                # Typed id — reject at once with the example screenshot.
                self._schedule(client, chat_jid, decision, delay=0.0)
                return
            # A confirmation or a direct intent answer goes out normally.
            self._schedule(client, chat_jid, decision)
        except Exception as exc:
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            self._warn("auto reply worker failed: %s", exc)

    def _remember_order_ids(
        self, chat_jid: str, fresh: Optional[List[str]] = None
    ) -> List[str]:
        """This chat's distinct order ids, in first-seen order.

        Everything already recorded in the store, plus anything this message's
        OCR just found.  Two or more of them means the customer ordered twice,
        which is what drives the "you have sent N orders" note.
        """
        keys: List[str] = []
        for value in (fresh or []):
            key = str(value or "").strip()
            if key and key not in keys:
                keys.append(key)
        stored = str(
            (self.store.get(self.account, chat_jid) if self.store else {}).get(
                "order_ids"
            ) or ""
        )
        for key in (part.strip() for part in stored.split(",")):
            if key and key not in keys:
                keys.append(key)
        if fresh:
            if self.store is not None:
                try:
                    self.store.remember_order_ids(
                        self.account, chat_jid, keys
                    )
                except Exception as exc:
                    self._warn("auto reply order ids save failed: %s", exc)
            if len(keys) > 1:
                self._info(
                    "chat %s carries %d order ids: %s",
                    chat_jid, len(keys), ", ".join(keys),
                )
        return keys

    def _claim_confirmation(self, chat_jid: str, order_id: str) -> bool:
        """Reserve this chat's single confirmation (False when already claimed).

        The reply is delayed 4-20 s and the stored ``last_action`` only changes
        after the send, so a burst of photos would otherwise each decide
        CONFIRM.  This claim is written at decision time and cleared when the
        confirmation has actually gone out.
        """
        key = str(order_id or "").strip()
        if not key:
            return True
        with self._lock:
            if str(chat_jid) in self._confirm_claims:
                # Reserved by a send that is still waiting in *this* process —
                # the delay tops out near 30 s, so it cannot be a dead claim.
                return False
            if self.store is not None:
                try:
                    if not self.store.claim_confirmation(
                        self.account, chat_jid, key
                    ):
                        return False
                except Exception as exc:
                    self._warn("auto reply claim failed: %s", exc)
            self._confirm_claims.add(str(chat_jid))
            return True

    def _ask_image(self) -> str:
        """The picture shown with the ask.

        The seller wants the example screenshot next to the template, so an
        empty ``example_image`` falls back to the reject example (the same
        picture) instead of sending a bare text.  A path that is not on disk
        is ignored — a missing file must never turn an ask into an error.
        """
        image = self._usable_image(getattr(self.settings, "example_image", ""))
        if image:
            return image
        return self._usable_image(
            getattr(self.settings, "example_reject_image", "")
        )

    def _remind_image(self) -> str:
        """The picture shown with the SECOND template (the reminder).

        The seller marks the example screenshot on this exact picture, so the
        reminder prefers it: ``example_image`` first, then the reject example.
        """
        return self._ask_image()

    def _usable_image(self, value: Any) -> str:
        """A configured image path only when the file is really on disk."""
        path = str(value or "").strip()
        if path and os.path.isfile(path):
            return path
        if path:
            self._warn(
                "auto reply example image is missing on disk (%s) - the reply "
                "goes out as text only", path,
            )
        return ""

    def _hold_pending(self, chat_jid: str, decision: Decision) -> None:
        """Remember the id and stay quiet until the frame photo arrives."""
        if self.store is not None:
            try:
                self.store.mark_order_seen(
                    self.account, chat_jid, decision.order_id
                )
            except Exception as exc:
                self._warn("auto reply pending id save failed: %s", exc)
        self._info(
            "order id %s seen for %s - waiting for the frame photo",
            decision.order_id, chat_jid,
        )

    def _history_has_order(self, chat_jid: str) -> bool:
        """True when this chat already carries an order id.

        A chat whose screenshot arrived while the bot was off would otherwise
        be asked for an id the customer already sent.  The answer is cached for
        this run; a screenshot the bot sees live is handled by the state store.
        """
        with self._lock:
            if chat_jid in self._history_orders:
                return self._history_orders[chat_jid]
        found = self._scan_history_for_order(chat_jid)
        with self._lock:
            self._history_orders[chat_jid] = found
        return found

    def _scan_history_for_order(self, chat_jid: str) -> bool:
        store = getattr(self.session, "store", None)
        reader = getattr(store, "get_messages", None)
        if not callable(reader):
            return False
        try:
            history = reader(self.account, chat_jid, self._HISTORY_MESSAGES)
        except Exception as exc:
            self._warn("auto reply history read failed for %s: %s", chat_jid, exc)
            return False
        images = 0
        for item in history or []:
            text = str(item.get("text") or "").strip()
            if bool(item.get("fromMe")):
                if text and self._text_has_order_id(text):
                    return True
                continue
            if str(item.get("type") or "") != "image":
                continue
            if images >= self._HISTORY_IMAGE_LIMIT:
                break
            images += 1
            if self._history_image_has_id(chat_jid, str(item.get("id") or "")):
                return True
        return False

    def _text_has_order_id(self, text: str) -> bool:
        """True when a message text carries an order id.

        The seller pastes the full id into the chat (15-18 digits, or a long
        crop), and the label-free extractor refuses a bare number, so the
        history check looks for a **long digit run** as well: a phone number
        (10-12 digits with its country code) stays below that length.
        """
        text = str(text or "")
        if not text.strip():
            return False
        if self.detector.text_has_id(text):
            return True
        return any(len(run) >= 13 for run in re.findall(r"\d+", text))

    def _history_image_has_id(self, chat_jid: str, message_id: str) -> bool:
        if not message_id:
            return False
        store = getattr(self.session, "store", None)
        proto_reader = getattr(store, "get_proto", None)
        downloader = getattr(self.session, "download", None)
        if not callable(proto_reader) or not callable(downloader):
            return False
        try:
            proto = proto_reader(self.account, chat_jid, message_id)
            if not proto:
                return False
            data = downloader(proto)
        except Exception as exc:
            self._warn("auto reply history media failed for %s: %s", chat_jid, exc)
            return False
        if not data:
            return False
        found, ok = self._image_id(data)
        return bool(ok and found)

    def _cancel_ask(self, chat_jid: str) -> None:
        """Drop any pending ask for this chat.  Called on EVERY new message."""
        with self._lock:
            event = self._ask_timers.pop(chat_jid, None)
        if event is not None:
            event.set()

    def _cancel_reminder(self, chat_jid: str) -> None:
        """Drop a pending SECOND-template reminder for this chat."""
        with self._lock:
            event = self._remind_timers.pop(chat_jid, None)
        if event is not None:
            event.set()

    def _arm_ask(self, client: Any, chat_jid: str, has_media: bool = False) -> None:
        """Wait ask_wait_seconds, then ask — unless a new message cancels it."""
        with self._lock:
            event = self._ask_timers.pop(chat_jid, None)
            if event is not None:
                event.set()
            cancel = threading.Event()
            self._ask_timers[chat_jid] = cancel
            rearms = self._ask_rearms.get(chat_jid, 0) + 1
            self._ask_rearms[chat_jid] = rearms
        # After two fresh windows, stop waiting the full window — a chatty
        # customer who never sends an id must still get the ask — but keep a
        # short grace so a burst of replayed messages cannot fire it at once.
        # A chat with product photos may be waiting on its order screenshot, so
        # it gets the longer patience window before the ask goes out.
        wait = float(getattr(self.settings, "ask_wait_seconds", 30.0))
        if has_media and bool(getattr(self.settings, "photos_wait_for_id", True)):
            wait = max(wait, float(
                getattr(self.settings, "order_wait_seconds", wait)
            ))
        if rearms > self._MAX_ASK_REARMS:
            wait = min(15.0, wait)

        def wait_then_ask() -> None:
            if cancel.wait(wait):  # a new message cancelled us
                return
            now = time.time()
            with self._lock:
                if self._ask_timers.get(chat_jid) is not cancel:
                    return
                self._ask_timers.pop(chat_jid, None)
                last = float(self._last_ask_at.get(chat_jid) or 0.0)
                cooldown = float(
                    getattr(self.settings, "cooldown_seconds", 300.0)
                )
                if last and now - last < cooldown:
                    self._info("ask skipped for %s (cooldown)", chat_jid)
                    return
            state = self.store.get(self.account, chat_jid) if self.store else {}
            if str(state.get("last_action") or "") == CONFIRM:
                self._info("ask skipped for %s (confirmed)", chat_jid)
                return
            if bool(state.get("pending_confirm")):
                self._info(
                    "ask skipped for %s (waiting for the frame photo)", chat_jid
                )
                return
            if str(state.get("last_action") or "") == ASK:
                self._info("ask skipped for %s (already asked)", chat_jid)
                return
            with self._lock:
                self._last_ask_at[chat_jid] = now
                self._ask_rearms.pop(chat_jid, None)
            self._info("asking %s for an order id screenshot", chat_jid)
            decision = Decision(
                ASK,
                text=str(getattr(self.settings, "ask_order_id", "") or ""),
                image=self._ask_image(),
                reason="no_order_id_after_wait",
            )
            # The waiting window is the delay — don't add a second random one.
            # Once the first ask is queued, start the 2-minute window for the
            # SECOND template (cancelled by any new message).
            self._schedule(client, chat_jid, decision, delay=0.0)
            self._arm_reminder(client, chat_jid)

        threading.Thread(
            target=wait_then_ask, name="auto-reply-ask-wait", daemon=True
        ).start()

    def _arm_reminder(self, client: Any, chat_jid: str) -> None:
        """Send the SECOND template after ``remind_after_seconds`` of silence.

        The first ask went out (or the id was held waiting for the frame
        photo).  If the customer sends nothing — no order-id screenshot, no
        frame photo — within the window, this sends ``remind_order_id`` with
        the example picture, exactly once.  Every new message cancels it
        (``_cancel_reminder``), so a customer who replies is never nudged.
        """
        delay = float(getattr(self.settings, "remind_after_seconds", 120.0))
        if delay <= 0:
            return
        with self._lock:
            previous = self._remind_timers.pop(chat_jid, None)
            if previous is not None:
                previous.set()
            cancel = threading.Event()
            self._remind_timers[chat_jid] = cancel

        def wait_then_remind() -> None:
            if cancel.wait(delay):
                return
            with self._lock:
                if self._remind_timers.get(chat_jid) is not cancel:
                    return
                self._remind_timers.pop(chat_jid, None)
            state = self.store.get(self.account, chat_jid) if self.store else {}
            if str(state.get("last_action") or "") == CONFIRM:
                self._info("reminder skipped for %s (confirmed)", chat_jid)
                return
            # The nudge is for a customer who sent NEITHER the order-id
            # screenshot NOR the frame photo.  A chat that already got its
            # order confirmed never gets nudged; a chat waiting for the frame
            # photo (id already on file) gets one reminder too, because the
            # seller wants the photo eventually — but an answered chat does
            # not.
            text = str(getattr(self.settings, "remind_order_id", "") or "").strip()
            if not text:
                return
            self._info(
                "reminding %s with the second template", chat_jid
            )
            decision = Decision(
                ASK,
                text=text,
                image=self._remind_image(),
                reason="remind_after_wait",
            )
            # The window is the delay — no second random one.
            self._schedule(client, chat_jid, decision, delay=0.0)

        threading.Thread(
            target=wait_then_remind, name="auto-reply-remind-wait", daemon=True
        ).start()

    def _send_allowed(self, cancel: threading.Event) -> bool:
        """True only while this service is running and still enabled."""
        return not cancel.is_set() and self._started and self.settings.enabled

    def _schedule(
        self, client: Any, chat_jid: str, decision: Decision,
        delay: Any = None,
    ) -> None:
        if not self._started or not self.settings.enabled:
            return
        if delay is None:
            delay = float(self.delay_func(self.settings))
        else:
            delay = float(delay)
        cancel = threading.Event()

        def deliver() -> None:
            try:
                # Event.wait, not sleep: stop() sets this event and a queued
                # reply disappears immediately instead of firing minutes later.
                if cancel.wait(timeout=max(0.0, delay)):
                    return
                if not self._send_allowed(cancel):
                    return
                sender = self.sender or DefaultSender(client)
                if (
                    decision.action == CONFIRM
                    and decision.order_id
                    and bool(getattr(self.settings, "send_order_id_first", True))
                ):
                    if not self._send_allowed(cancel):
                        return
                    sender.send_text(chat_jid, decision.order_id)
                    if decision.text:
                        if cancel.wait(timeout=max(0.0, min(
                            float(getattr(self.settings, "gap_after_text_seconds", 1.2)),
                            5.0,
                        ))):
                            return
                if decision.text:
                    if not self._send_allowed(cancel):
                        return
                    sender.send_text(chat_jid, decision.text)
                if decision.image:
                    if decision.text:
                        if cancel.wait(timeout=max(0.0, float(
                            getattr(self.settings, "gap_after_text_seconds", 1.2)
                        ))):
                            return
                    if not self._send_allowed(cancel):
                        return
                    sender.send_image(
                        chat_jid, decision.image, decision.image_caption or ""
                    )
                if self.store:
                    self.store.record_reply(
                        self.account, chat_jid, decision.action, decision.order_id
                    )
                with self._lock:
                    # The confirmation has gone out: release the decision-time
                    # claim so a genuinely NEW order later can be confirmed.
                    self._confirm_claims.discard(chat_jid)
                    self.replies_sent += 1
                self._info(
                    "replied %s to %s after %.1fs", decision.action, chat_jid, delay
                )
            except Exception as exc:
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                self._warn("auto reply send failed for %s: %s", chat_jid, exc)
            finally:
                with self._lock:
                    self.pending -= 1
                    self._send_tasks.pop(worker, None)
                    # A reply that never went out (stopped, disabled, a send
                    # error) must not keep the chat's claim reserved.
                    if self.pending <= 0:
                        self._confirm_claims.discard(chat_jid)

        worker = threading.Thread(target=deliver, name="auto-reply-send", daemon=True)
        with self._lock:
            # stop() may have run between the guard above and this point; do
            # not register (or start) a send it cannot cancel.
            if not self._started or not self.settings.enabled:
                return
            self.pending += 1
            self._send_tasks[worker] = cancel
        worker.start()

    def _schedule_test(self, client: Any, chat_jid: str) -> None:
        """Preview the exact reply the seller's customers would receive."""
        if not self._started or not self.settings.enabled:
            return
        cancel = threading.Event()

        def deliver() -> None:
            try:
                if cancel.wait(timeout=2.0):  # short — this is a test
                    return
                if not self._send_allowed(cancel):
                    return
                sender = self.sender or DefaultSender(client)
                sender.send_text(chat_jid, self.settings.ask_order_id)
                image = self._ask_image()
                if image:
                    if cancel.wait(timeout=max(0.0, float(
                        getattr(self.settings, "gap_after_text_seconds", 1.2)
                    ))):
                        return
                    if not self._send_allowed(cancel):
                        return
                    sender.send_image(chat_jid, image, "")
                self._info("self-test reply sent to %s", chat_jid)
            except Exception as exc:
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                self._warn("self-test send failed: %s", exc)
            finally:
                with self._lock:
                    self.pending -= 1
                    self._send_tasks.pop(worker, None)

        worker = threading.Thread(target=deliver, name="auto-reply-test", daemon=True)
        with self._lock:
            if not self._started or not self.settings.enabled:
                return
            self.pending += 1
            self._send_tasks[worker] = cancel
        worker.start()

    # -- helpers --------------------------------------------------------
    @staticmethod
    def choose_delay(settings: AutoReplySettings) -> float:
        if random.random() < float(getattr(settings, "long_delay_chance", 0.25)):
            return random.uniform(
                float(getattr(settings, "max_delay_seconds", 20)),
                float(getattr(settings, "long_delay_max_seconds", 30)),
            )
        return random.uniform(
            float(getattr(settings, "min_delay_seconds", 4)),
            float(getattr(settings, "max_delay_seconds", 20)),
        )

    def _image_id(self, data: bytes) -> tuple:
        """(order id, ocr_ok) for one image.

        ``ocr_ok`` is False when the OCR call itself failed, so a Lens outage
        never turns into "the customer did not send an id".
        """
        checker = getattr(self.detector, "image_id", None)
        if callable(checker):
            try:
                found, ok = checker(data)
                return str(found or "").strip(), bool(ok)
            except Exception as exc:
                self._warn("auto reply image check failed: %s", exc)
                return "", False
        return str(self.detector.first_id_from_image(data) or "").strip(), True

    def _default_images(self, event: Any) -> List[bytes]:
        message = getattr(event, "Message", None)
        if message is None:
            return []
        try:
            proto = message.SerializeToString()
        except Exception:
            return []
        try:
            return [self.session.download(proto)]
        except Exception as exc:
            self._warn("auto reply image download failed: %s", exc)
            return []

    def _contact_name(self, chat_jid: str) -> str:
        store = getattr(self.session, "store", None)
        if store is None:
            return ""
        try:
            info = store.get_contact(self.account, chat_jid) or {}
        except Exception:
            return ""
        for key in ("name", "full_name", "push_name", "first_name"):
            value = str(info.get(key) or "").strip()
            if value:
                return value
        return ""

    def _info(self, message: str, *args: Any) -> None:
        if self.log is not None:
            try:
                self.log.info(message, *args)
            except Exception:
                pass

    def _warn(self, message: str, *args: Any) -> None:
        if self.log is not None:
            try:
                self.log.warning(message, *args)
            except Exception:
                pass


def _jid(value: Any) -> str:
    user = str(getattr(value, "User", "") or "")
    server = str(getattr(value, "Server", "") or "")
    if user and server:
        return "%s@%s" % (user, server)
    return user or server


def _has_field(message: Any, name: str) -> bool:
    """True when a protobuf message really carries ``name``.

    Accessing ``message.imageMessage`` on a protobuf never returns None — it
    hands back an empty sub-message even when the field is unset.  A plain
    ``is not None`` test therefore calls every text message a photo, and the
    download then fails with "didn't find any attachments in message".
    ``HasField`` answers the real question; the getattr fallback keeps the
    test doubles (plain namespaces) working.
    """
    try:
        return bool(message.HasField(name))
    except Exception:
        return getattr(message, name, None) is not None


def _message_text(event: Any) -> str:
    message = getattr(event, "Message", None)
    if message is None:
        return ""
    conversation = getattr(message, "conversation", "")
    if conversation:
        return str(conversation)
    for attribute in (
        "extendedTextMessage",
        "imageMessage",
        "videoMessage",
        "documentMessage",
    ):
        if not _has_field(message, attribute):
            continue
        nested = getattr(message, attribute, None)
        if nested is None:
            continue
        value = getattr(nested, "text", "") or getattr(nested, "caption", "")
        if value:
            return str(value)
    return ""


def _message_has_media(event: Any) -> bool:
    message = getattr(event, "Message", None)
    if message is None:
        return False
    for attribute in ("imageMessage", "videoMessage", "documentMessage"):
        if _has_field(message, attribute):
            return True
    return False
