"""Unit tests for the auto_reply package.

No phone, no socket, no Lens, no sleeping: every external seam is injected.
The pure modules (scope / brain / templates / settings) need no fixtures.
"""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import pytest

from auto_reply import scope
from auto_reply.brain import ASK, CONFIRM, HOLD, INTENT, NONE, decide
from auto_reply.intent import (
    ASK_ORDER_ID,
    PRICE,
    THANKS,
    IntentMatcher,
)
from auto_reply.service import AutoReplyService
from auto_reply.settings import AutoReplySettings
from auto_reply.store import AutoReplyStore
from auto_reply.templates import render


class JID:
    def __init__(self, user, server="s.whatsapp.net"):
        self.User = user
        self.Server = server


# ---------------------------------------------------------------------------
# scope — the highest-risk rule
# ---------------------------------------------------------------------------
def test_scope_classification():
    assert scope.classify_chat(JID("919876543210"), "") == scope.PHONE
    assert scope.classify_chat(JID("919876543210"), "Ravi") == scope.NAMED
    # A purely numeric saved name is the seller's order chat, not a person.
    assert scope.classify_chat(JID("919876543210"), "12988") == scope.NUMERIC
    assert scope.classify_chat(JID("919876543210"), "8567") == scope.NUMERIC
    assert scope.classify_chat(JID("919876543210"), "1244.2343") == scope.NUMERIC
    assert scope.classify_chat(JID("919876543210"), "16888 .16889") == scope.NUMERIC
    # A name that is not purely numeric stays a named contact.
    assert scope.classify_chat(JID("919876543210"), "Ravi 12988") == scope.NAMED
    assert scope.classify_chat(JID("919876543210"), "12988 Ravi") == scope.NAMED
    assert scope.classify_chat(JID("123", "g.us"), "") == scope.GROUP
    assert scope.classify_chat(JID("919876543210"), "", from_me=True) == scope.SELF
    assert scope.classify_chat(JID("abc"), "") == scope.UNKNOWN


def test_numeric_and_unsaved_chats_are_the_ones_answered():
    """Only numeric saved names and no-name chats get a reply."""
    settings = AutoReplySettings()
    assert scope.is_allowed(scope.NUMERIC, settings) is True
    assert scope.is_allowed(scope.PHONE, settings) is True
    # A saved person's name is never answered.
    assert scope.is_allowed(scope.NAMED, settings) is False
    assert scope.is_allowed(scope.INTERNAL_ID, settings) is False
    assert scope.is_allowed(scope.GROUP, settings) is False


def test_numeric_answers_can_be_switched_off():
    settings = AutoReplySettings(reply_to_numeric_names=False)
    assert scope.is_allowed(scope.NUMERIC, settings) is False


def test_scope_opt_in_switches():
    settings = AutoReplySettings()
    assert scope.is_allowed(scope.PHONE, settings) is True
    assert scope.is_allowed(scope.NAMED, settings) is False
    assert scope.is_allowed(scope.INTERNAL_ID, settings) is False
    settings.reply_to_named_contacts = True
    settings.reply_to_internal_ids = True
    assert scope.is_allowed(scope.NAMED, settings) is True
    assert scope.is_allowed(scope.INTERNAL_ID, settings) is True
    assert scope.is_allowed(scope.GROUP, settings) is False


# ---------------------------------------------------------------------------
# templates / settings
# ---------------------------------------------------------------------------
def test_template_substitutes_known_placeholders_only():
    text = "Hi {name}, order {order_id} — {unknown}"
    assert render(text, {"name": "Priya", "order_id": "3421"}) == \
        "Hi Priya, order 3421 — {unknown}"


def test_settings_from_config_and_validation():
    settings = AutoReplySettings.from_config({
        "auto_reply": {
            "enabled": True,
            "min_delay_seconds": "oops",
            "max_delay_seconds": -5,
            "max_replies_per_chat": 99,
        }
    })
    assert settings.enabled is True
    assert settings.min_delay_seconds == 0.0
    assert settings.max_delay_seconds == 0.0
    assert settings.max_replies_per_chat == 20


# ---------------------------------------------------------------------------
# brain — pure decisions
# ---------------------------------------------------------------------------
def test_brain_asks_when_no_id():
    decision = decide(
        scope_allowed=True, has_id=False, has_media=True, order_id="",
        state={}, settings=AutoReplySettings(),
    )
    assert decision.action == ASK
    assert "18 digit" in decision.text


def test_brain_confirms_when_id_and_frame_photo_are_in():
    decision = decide(
        scope_allowed=True, has_id=True, has_media=True,
        order_id="342169589629518912", state={"has_frame": 1},
        settings=AutoReplySettings(),
    )
    assert decision.action == CONFIRM
    assert "confirmed" in decision.text.lower()
    assert decision.order_id == "342169589629518912"


def test_brain_waits_for_the_frame_photo_before_confirming():
    decision = decide(
        scope_allowed=True, has_id=True, has_media=True,
        order_id="342169589629518912", state={}, settings=AutoReplySettings(),
    )
    assert decision.action == HOLD
    assert decision.text == ""
    assert decision.order_id == "342169589629518912"


def test_brain_confirms_when_the_frame_photo_arrives_after_the_id():
    decision = decide(
        scope_allowed=True, has_id=False, has_media=True, order_id="",
        state={
            "last_action": "order_seen",
            "order_id": "342169589629518912",
            "pending_confirm": 1,
        },
        settings=AutoReplySettings(), is_frame_photo=True,
    )
    assert decision.action == CONFIRM
    assert decision.order_id == "342169589629518912"


def test_brain_does_not_ask_while_waiting_for_the_frame_photo():
    decision = decide(
        scope_allowed=True, has_id=False, has_media=False, order_id="",
        state={
            "last_action": "order_seen",
            "order_id": "3421",
            "pending_confirm": 1,
        },
        settings=AutoReplySettings(), has_text=True,
    )
    assert decision.action == NONE
    assert decision.reason == "awaiting_frame_photo"


def test_frame_photo_rule_can_be_switched_off():
    decision = decide(
        scope_allowed=True, has_id=True, has_media=True,
        order_id="342169589629518912",
        state={}, settings=AutoReplySettings(require_frame_photo=False),
    )
    assert decision.action == CONFIRM


def test_brain_never_repeats_an_ask_or_a_confirmation():
    settings = AutoReplySettings()
    asked = decide(
        scope_allowed=True, has_id=False, has_media=True, order_id="",
        state={"last_action": ASK, "reply_count": 1}, settings=settings,
    )
    assert asked.action == NONE and asked.reason == "already_asked"
    confirmed = decide(
        scope_allowed=True, has_id=True, has_media=False, order_id="3421",
        state={"last_action": CONFIRM, "order_id": "3421", "reply_count": 2},
        settings=settings,
    )
    assert confirmed.action == NONE and confirmed.reason == "already_confirmed"


def test_brain_respects_cap_and_cooldown():
    settings = AutoReplySettings(cooldown_seconds=300, max_replies_per_chat=3)
    capped = decide(
        scope_allowed=True, has_id=False, has_media=True, order_id="",
        state={"reply_count": 3}, settings=settings, now=1000,
    )
    assert capped.reason == "cap"
    cooling = decide(
        scope_allowed=True, has_id=False, has_media=True, order_id="",
        state={"reply_count": 0, "last_reply_at": 900}, settings=settings, now=1000,
    )
    assert cooling.reason == "cooldown"
    assert decide(
        scope_allowed=False, has_id=True, has_media=False, order_id="3421",
        state={}, settings=settings,
    ).reason == "scope"


def test_brain_never_asks_again_after_a_confirmed_order():
    settings = AutoReplySettings()
    for media in (True, False):
        decision = decide(
            scope_allowed=True, has_id=False, has_media=media, order_id="",
            state={"order_id": "3420026566347011", "last_action": CONFIRM},
            settings=settings, now=1000,
        )
        assert decision.action == NONE
        assert decision.reason == "already_confirmed"


# ---------------------------------------------------------------------------
# intent layer (keyword fallback needs no model)
# ---------------------------------------------------------------------------
def test_keyword_intent_matches_and_rejects_unknown():
    matcher = IntentMatcher()
    assert matcher.match("price kya hai?").intent == PRICE
    assert matcher.match("order id kahan hai").intent == ASK_ORDER_ID
    assert matcher.match("dhanyavaad").intent == THANKS
    assert matcher.match("today weather kaisa hai").intent == ""
    assert matcher.match("").intent == ""


def test_embedding_intent_with_fake_embedder():
    class FakeEmbedder:
        def encode(self, texts):
            vectors = {
                "price kya hai": [1.0, 0.0],
                "price bataiye": [1.0, 0.0],
                "order id kahan hai": [0.0, 1.0],
                "kitna hoga": [0.9, 0.1],
                "screenshot bhejun?": [0.0, 0.9],
                "bhej diya": [0.5, 0.5],
                "check karo": [0.5, 0.5],
                "done": [0.5, 0.5],
                "i sent it": [0.5, 0.5],
                "screenshot bhej diya": [0.5, 0.5],
                "ho gaya": [0.5, 0.5],
                "delivery kab hogi": [0.1, 0.9],
                "kab aayega": [0.1, 0.9],
                "delivery date kya hai": [0.1, 0.9],
                "when will it arrive": [0.1, 0.9],
                "order kab milega": [0.1, 0.9],
                "ship kab hoga": [0.1, 0.9],
                "thanks": [0.8, 0.2],
                "thank you": [0.8, 0.2],
                "dhanyavaad": [0.8, 0.2],
                "shukriya": [0.8, 0.2],
                "ok thanks": [0.8, 0.2],
                "bahut dhanyavaad": [0.8, 0.2],
                "where is the order id": [0.0, 1.0],
                "send order id screenshot": [0.0, 1.0],
                "order id kya hai": [0.0, 1.0],
                "yahan order id nahi dikha": [0.0, 1.0],
                "order number bheju?": [0.0, 1.0],
                "order id kaise pata karein": [0.0, 1.0],
            }
            return [vectors.get(t, [0.0, 0.0]) for t in texts]

    matcher = IntentMatcher(embedder=FakeEmbedder(), threshold=0.7)
    assert matcher.match("price bataiye").intent == PRICE
    assert matcher.match("order id kahan hai").intent == ASK_ORDER_ID
    assert matcher.match("kuch bhi").intent == ""


def test_brain_answers_recognised_intent_and_ignores_unknown():
    settings = AutoReplySettings()
    intent = IntentMatcher().match("price kya hai")
    decision = decide(
        scope_allowed=True, has_id=False, has_media=False, order_id="",
        state={}, settings=settings, intent=intent, has_text=True,
    )
    assert decision.action == INTENT
    assert decision.text == settings.price_reply

    unknown = decide(
        scope_allowed=True, has_id=False, has_media=False, order_id="",
        state={}, settings=settings, intent=IntentMatcher().match("random text"),
        has_text=True,
    )
    assert unknown.action == NONE and unknown.reason == "unknown_intent"


def test_first_message_template_is_exactly_the_seller_text():
    expected = (
        "👉After  order on Meesho please send details with in 30 minutes 🚨\n"
        "👉please Send 18 digit order ID number Screenshot.\n\n\n"
        "👉मीशो पर ऑर्डर देने के बाद कृपया 30 मिनट के अंदर विवरण भेजें\n\n"
        "👉कृपया 18 अंकों का ऑर्डर आईडी नंबर स्क्रीनशॉट भेजें।\n\n"
        "📌 Please do not call just message only.\n"
        "We will reply 1-3 hours ✅️\n"
        "Thanks 😊"
    )
    assert AutoReplySettings().ask_order_id == expected
    from auto_reply.templates import ASK_ORDER_ID

    assert ASK_ORDER_ID == expected


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------
def test_store_counts_replies_and_keeps_order_id(tmp_path):
    store = AutoReplyStore(str(tmp_path / "auto_reply.db"))
    assert store.get("tg", "919876543210") == {}
    store.record_reply("tg", "919876543210", ASK)
    store.record_reply("tg", "919876543210", CONFIRM, "3421")
    row = store.get("tg", "919876543210")
    assert row["reply_count"] == 2
    assert row["last_action"] == CONFIRM
    assert row["order_id"] == "3421"
    assert store.clear("tg", "919876543210") == 1


def test_store_holds_the_id_until_the_frame_photo(tmp_path):
    store = AutoReplyStore(str(tmp_path / "auto_reply.db"))
    store.mark_order_seen("tg", "jid", "3421")
    row = store.get("tg", "jid")
    assert row["order_id"] == "3421"
    assert row["pending_confirm"] == 1
    assert row["has_frame"] == 0

    store.mark_frame("tg", "jid")
    row = store.get("tg", "jid")
    assert row["has_frame"] == 1
    assert row["pending_confirm"] == 1

    store.record_reply("tg", "jid", CONFIRM, "3421")
    row = store.get("tg", "jid")
    assert row["last_action"] == CONFIRM
    assert row["pending_confirm"] == 0
    assert row["has_frame"] == 0


def test_store_migrates_an_old_chats_table(tmp_path):
    import sqlite3

    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE chats (account TEXT NOT NULL, chat_jid TEXT NOT NULL, "
        "last_action TEXT NOT NULL DEFAULT '', last_reply_at REAL NOT NULL DEFAULT 0, "
        "reply_count INTEGER NOT NULL DEFAULT 0, order_id TEXT NOT NULL DEFAULT '', "
        "created_at REAL NOT NULL, updated_at REAL NOT NULL, "
        "PRIMARY KEY (account, chat_jid))"
    )
    con.execute("INSERT INTO chats VALUES ('tg','jid','ask',1,1,'',1,1)")
    con.commit()
    con.close()

    store = AutoReplyStore(path)
    row = store.get("tg", "jid")
    assert row["last_action"] == "ask"
    assert row["has_frame"] == 0
    assert row["pending_confirm"] == 0


# ---------------------------------------------------------------------------
# service — injected fakes, end to end
# ---------------------------------------------------------------------------
class FakeDetector:
    def __init__(self, order_id="", typed=None):
        self.order_id = order_id
        self.typed = bool(order_id) if typed is None else typed

    def text_has_id(self, text):
        return self.typed

    def first_id(self, text):
        return self.order_id

    def image_has_id(self, data):
        return bool(self.order_id)

    def first_id_from_image(self, data):
        return self.order_id


class FakeSender:
    def __init__(self):
        self.texts = []
        self.images = []

    def send_text(self, jid, text):
        self.texts.append((jid, text))

    def send_image(self, jid, path, caption=""):
        self.images.append((jid, path, caption))


class FakeSession:
    def __init__(self, state_dir):
        self.jid = "910000000000@s.whatsapp.net"
        self.state_dir = state_dir
        self.store = SimpleNamespace(get_contact=lambda account, jid: {})
        self.listeners = []
        self.add_message_listener = self.listeners.append
        self.remove_message_listener = self.listeners.remove


class FakeSource:
    def __init__(self, chat, from_me=False):
        self.Chat = chat
        self.Sender = JID("910000000000")
        self.IsFromMe = from_me


class FakeMessage:
    def __init__(self, text="", image=False):
        self.conversation = text
        self.imageMessage = object() if image else None


class FakeEvent:
    def __init__(self, chat, text="", image=False, from_me=False):
        self.Info = SimpleNamespace(MessageSource=FakeSource(chat, from_me))
        self.Message = FakeMessage(text, image)


def _service(tmp_path, detector, store=None):
    session = FakeSession(str(tmp_path))
    sender = FakeSender()
    service = AutoReplyService(
        "tg", session,
        settings=AutoReplySettings(enabled=True, ask_wait_seconds=0,
                                   photos_wait_for_id=False),
        store=store or AutoReplyStore(str(tmp_path / "ar.db")),
        detector=detector, sender=sender,
        image_fetcher=lambda event: [b"jpeg"],
        delay_func=lambda settings: 0.0,
        sleep_func=lambda seconds: None,
    )
    service.start()
    return service, session, sender


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_service_asks_for_a_photo_without_id(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    assert "18 digit" in sender.texts[0][1]
    assert _wait(lambda: service.replies_sent == 1)
    assert service.store.get("tg", "919876543210@s.whatsapp.net")["last_action"] == ASK
    service.stop()


def test_three_quick_photos_send_only_one_ask(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    jid = JID("919876543210")
    for _ in range(3):
        service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    time.sleep(0.3)
    assert len(sender.texts) == 1
    service.stop()


def test_the_second_template_reminds_after_the_window(tmp_path):
    """The seller's rule: first ask, then ONE nudge after 2 minutes of silence."""
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.remind_after_seconds = 0.3
    service.settings.remind_order_id = "Please send the order ID screenshot 🙏"
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    # The first ask goes out ...
    assert _wait(lambda: len(sender.texts) == 1)
    assert "18 digit" in sender.texts[0][1]
    # ... and the SECOND template follows after the (short) window.
    assert _wait(lambda: len(sender.texts) == 2, timeout=3.0)
    assert sender.texts[1][1] == "Please send the order ID screenshot 🙏"
    assert service.store.get("tg", "919876543210@s.whatsapp.net")["last_action"] == ASK
    service.stop()


def test_a_reply_cancels_the_second_template(tmp_path):
    """A customer who answers is never nudged."""
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.remind_after_seconds = 0.3
    service.settings.remind_order_id = "Please send the order ID screenshot 🙏"
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    # A new message (still no id) cancels the pending reminder ...
    service.handle_message(None, FakeEvent(jid, text="hello?"))
    time.sleep(0.6)
    assert len(sender.texts) == 1  # no nudge fired
    service.stop()


def test_the_reminder_is_off_when_the_window_is_zero(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.remind_after_seconds = 0
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    time.sleep(0.5)
    assert len(sender.texts) == 1
    service.stop()


def test_duplicate_message_id_is_handled_once(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    event = FakeEvent(JID("919876543210"), image=True)
    event.Info.ID = "3EB0A1B2C3D4"
    service.handle_message(None, event)
    service.handle_message(None, event)
    assert _wait(lambda: len(sender.texts) == 1)
    time.sleep(0.3)
    assert len(sender.texts) == 1
    service.stop()


def _proto_event(message, user="919876543210", from_me=False):
    return SimpleNamespace(
        Info=SimpleNamespace(MessageSource=FakeSource(JID(user), from_me)),
        Message=message,
    )


def test_a_real_text_protobuf_is_not_treated_as_a_photo():
    from auto_reply.service import _message_has_media, _message_text
    from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message

    event = _proto_event(Message(conversation="Already send"))
    assert _message_text(event) == "Already send"
    assert _message_has_media(event) is False


def test_a_real_image_protobuf_is_media_and_its_caption_is_the_text():
    from auto_reply.service import _message_has_media, _message_text
    from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import ImageMessage, Message

    event = _proto_event(Message(imageMessage=ImageMessage(caption="order id")))
    assert _message_has_media(event) is True
    assert _message_text(event) == "order id"


def test_a_reaction_and_a_revoked_message_are_silent(tmp_path):
    from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import (
        Message,
        ProtocolMessage,
        ReactionMessage,
    )

    service, session, sender = _service(tmp_path, FakeDetector(""))
    fetched = []
    service.image_fetcher = lambda event: fetched.append(1) or [b"jpeg"]
    service.handle_message(None, _proto_event(Message(reactionMessage=ReactionMessage(text="x"))))
    service.handle_message(None, _proto_event(Message(protocolMessage=ProtocolMessage(type=0))))
    time.sleep(0.3)
    assert fetched == []
    assert sender.texts == []
    service.stop()


def test_a_real_image_protobuf_reaches_the_fetcher(tmp_path):
    from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import ImageMessage, Message

    service, session, sender = _service(tmp_path, FakeDetector(""))
    fetched = []
    service.image_fetcher = lambda event: fetched.append(1) or [b"jpeg"]
    service.handle_message(None, _proto_event(Message(imageMessage=ImageMessage())))
    assert _wait(lambda: bool(fetched))
    assert _wait(lambda: len(sender.texts) == 1)
    assert "18 digit" in sender.texts[0][1]
    service.stop()


def test_photo_after_the_ask_does_not_ask_again(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    service.handle_message(None, FakeEvent(jid, image=True))
    time.sleep(0.3)
    assert len(sender.texts) == 1
    service.stop()


def test_ocr_failure_never_asks_for_the_id(tmp_path):
    class BrokenDetector:
        def text_has_id(self, text):
            return False

        def first_id_from_image(self, data):
            return ""

        def image_id(self, data):
            return "", False

    service, session, sender = _service(tmp_path, BrokenDetector())
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    time.sleep(0.3)
    assert sender.texts == []
    service.stop()


def test_media_that_cannot_be_downloaded_is_silent(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.image_fetcher = lambda event: []
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    time.sleep(0.3)
    assert sender.texts == []
    service.stop()


def test_order_screenshot_cancels_a_pending_ask(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.ask_wait_seconds = 60  # a long window
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    time.sleep(0.05)
    assert sender.texts == []  # no ask while the window is open

    # Customer sends the order screenshot before the window ends.
    service.detector = FakeDetector("342169589629518912")
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    assert _wait(lambda: len(sender.texts) == 2)
    assert sender.texts[0][1] == "342169589629518912"
    assert "confirmed" in sender.texts[1][1].lower()
    time.sleep(0.1)
    assert len(sender.texts) == 2  # the pending ask never fires
    service.stop()


def test_frame_photo_first_then_order_screenshot_confirms(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.ask_wait_seconds = 60
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    time.sleep(0.05)
    assert sender.texts == []

    service.detector = FakeDetector("342169589629518912")
    service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 2)
    assert sender.texts[0][1] == "342169589629518912"
    time.sleep(0.1)
    assert len(sender.texts) == 2
    service.stop()


def test_order_id_alone_is_held_until_the_frame_photo(tmp_path):
    service, session, sender = _service(
        tmp_path, FakeDetector("342169589629518912")
    )
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    time.sleep(0.2)
    assert sender.texts == []
    row = service.store.get("tg", "919876543210@s.whatsapp.net")
    assert row["order_id"] == "342169589629518912"
    assert row["pending_confirm"] == 1

    service.detector = FakeDetector("")
    service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 2)
    assert sender.texts[0][1] == "342169589629518912"
    assert "confirmed" in sender.texts[1][1].lower()
    row = service.store.get("tg", "919876543210@s.whatsapp.net")
    assert row["last_action"] == CONFIRM
    assert row["pending_confirm"] == 0
    assert row["has_frame"] == 0
    service.stop()


def test_a_repeat_customer_gets_the_next_order_confirmed(tmp_path):
    service, session, sender = _service(
        tmp_path, FakeDetector("342169589629518912")
    )
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    time.sleep(0.1)
    service.detector = FakeDetector("")
    service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 2)
    time.sleep(0.2)

    service.detector = FakeDetector("342169589629518913")
    service.handle_message(None, FakeEvent(jid, image=True))
    time.sleep(0.2)
    assert len(sender.texts) == 2
    service.detector = FakeDetector("")
    service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 4)
    assert sender.texts[2][1] == "342169589629518913"
    assert "confirmed" in sender.texts[3][1].lower()
    service.stop()


def test_the_ask_is_skipped_when_the_seller_already_typed_the_id(tmp_path):
    class HistoryDetector(FakeDetector):
        def __init__(self):
            super().__init__("")

        def text_has_id(self, text):
            return "354880852668040" in str(text)

    service, session, sender = _service(tmp_path, HistoryDetector())
    session.store = SimpleNamespace(
        get_contact=lambda account, jid: {},
        get_messages=lambda account, jid, limit=40: [
            {"id": "m2", "fromMe": True, "type": "text",
             "text": "354880852668040"},
        ],
    )
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    time.sleep(0.3)
    assert sender.texts == []
    service.stop()


def test_the_ask_is_skipped_for_a_bare_long_id_typed_by_the_seller(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    session.store = SimpleNamespace(
        get_contact=lambda account, jid: {},
        get_messages=lambda account, jid, limit=40: [
            {"id": "m2", "fromMe": True, "type": "text",
             "text": "354880852668040"},
        ],
    )
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    time.sleep(0.3)
    assert sender.texts == []
    service.stop()


def test_a_phone_number_in_the_history_does_not_suppress_the_ask(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    session.store = SimpleNamespace(
        get_contact=lambda account, jid: {},
        get_messages=lambda account, jid, limit=40: [
            {"id": "m2", "fromMe": True, "type": "text",
             "text": "919876543210"},
        ],
    )
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    service.stop()


def test_the_ask_is_skipped_when_a_stored_screenshot_has_the_id(tmp_path):
    class HistoryDetector(FakeDetector):
        def __init__(self):
            super().__init__("")

        def image_id(self, data):
            if data == b"screenshot":
                return "354880852668040", True
            return "", True

    service, session, sender = _service(tmp_path, HistoryDetector())
    session.store = SimpleNamespace(
        get_contact=lambda account, jid: {},
        get_messages=lambda account, jid, limit=40: [
            {"id": "m1", "fromMe": False, "type": "image", "text": ""},
        ],
        get_proto=lambda account, jid, message_id: b"proto",
    )
    session.download = lambda proto: b"screenshot"
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    time.sleep(0.3)
    assert sender.texts == []
    service.stop()


def test_the_ask_still_goes_out_when_the_history_has_no_id(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    session.store = SimpleNamespace(
        get_contact=lambda account, jid: {},
        get_messages=lambda account, jid, limit=40: [
            {"id": "m1", "fromMe": False, "type": "image", "text": ""},
        ],
    )
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    assert "18 digit" in sender.texts[0][1]
    service.stop()


def test_typed_order_id_is_rejected_with_the_example_image(tmp_path):
    # Customer typed the id and sent a frame photo - no screenshot id.
    example = tmp_path / "example-reject.jpg"
    example.write_bytes(b"jpeg")
    service, session, sender = _service(tmp_path, FakeDetector("", typed=True))
    service.settings.example_reject_image = str(example)
    service.handle_message(
        None,
        FakeEvent(JID("919876543210"), text="342169589629518912", image=True),
    )
    assert _wait(lambda: len(sender.images) == 1)
    assert sender.images[0][1] == str(example)
    assert sender.images[0][2] == "Please send order id number screenshot"
    assert sender.texts == []  # caption only, no separate text message
    service.stop()


def test_a_reject_without_a_configured_example_is_text_only(tmp_path):
    # The shipped default points at no picture (a developer path must never
    # ship), so the reject still answers - with the caption as a plain text.
    assert AutoReplySettings().example_reject_image == ""
    decision = decide(
        scope_allowed=True, has_id=False, has_media=True, order_id="",
        state={}, settings=AutoReplySettings(), typed_id=True,
    )
    assert decision.action == "reject"
    assert decision.image == ""
    assert decision.text == "Please send order id number screenshot"

    service, session, sender = _service(tmp_path, FakeDetector("", typed=True))
    service.handle_message(
        None,
        FakeEvent(JID("919876543210"), text="342169589629518912", image=True),
    )
    assert _wait(lambda: len(sender.texts) == 1)
    assert sender.texts[0][1] == "Please send order id number screenshot"
    assert sender.images == []
    service.stop()


def test_a_missing_example_picture_degrades_to_text_not_silence(tmp_path):
    """The customer 9907015223 case: the configured example path did not exist.

    The ask/confirm carried a picture path to a file that is not on disk, the
    send raised "No such file or directory", and the customer got NOTHING.
    A missing picture must degrade to a text-only reply, never to silence.
    """
    missing = tmp_path / "nowhere" / "example pic.jpg"
    assert not missing.exists()

    # The brain drops a missing image from every decision it makes.
    settings = AutoReplySettings()
    settings.example_image = str(missing)
    settings.example_reject_image = str(missing)
    ask = decide(
        scope_allowed=True, has_id=False, has_media=True, order_id="",
        state={}, settings=settings,
    )
    assert ask.action == ASK
    assert ask.image == ""
    assert ask.text  # the template still goes out as text

    typed = decide(
        scope_allowed=True, has_id=False, has_media=True, order_id="",
        state={}, settings=settings, typed_id=True,
    )
    assert typed.action == "reject"
    assert typed.image == ""
    assert typed.text == "Please send order id number screenshot"

    # And the service's ask image does the same.
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.example_image = str(missing)
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    assert sender.images == []
    assert "18 digit" in sender.texts[0][1]
    service.stop()


def test_screenshot_id_wins_even_if_id_also_typed(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.ask_wait_seconds = 60
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    time.sleep(0.05)
    assert sender.texts == []
    service.detector = FakeDetector("342169589629518912", typed=True)
    service.handle_message(
        None,
        FakeEvent(jid, text="342169589629518912", image=True),
    )
    assert _wait(lambda: len(sender.texts) == 2)
    assert sender.texts[0][1] == "342169589629518912"
    assert "confirmed" in sender.texts[1][1].lower()
    assert sender.images == []
    service.stop()


def test_service_confirms_when_id_and_frame_photo_are_in(tmp_path):
    service, session, sender = _service(
        tmp_path, FakeDetector("342169589629518912")
    )
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    time.sleep(0.2)
    assert sender.texts == []
    service.detector = FakeDetector("")
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    assert _wait(lambda: len(sender.texts) == 2)
    assert sender.texts[0][1] == "342169589629518912"
    assert "confirmed" in sender.texts[1][1].lower()
    service.stop()


def test_confirm_can_be_configured_without_the_id_first(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.ask_wait_seconds = 60
    service.settings.send_order_id_first = False
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    time.sleep(0.1)
    assert sender.texts == []
    service.detector = FakeDetector("342169589629518912")
    service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    assert "confirmed" in sender.texts[0][1].lower()
    service.stop()


def test_service_ignores_named_and_internal_id_chats(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector("3421", typed=False))
    service.handle_message(None, FakeEvent(JID("919876543210"), text="hi"))
    assert _wait(lambda: len(sender.texts) == 1)
    # A saved name / internal-id chat is classified before any worker starts.
    service.settings.reply_to_named_contacts = False
    service.handle_message(None, FakeEvent(JID("919876543210"), text="hi"))
    time.sleep(0.05)
    assert len(sender.texts) == 1  # already asked/state, not a new named contact
    service.stop()


def test_service_builds_its_own_store_and_detector(tmp_path):
    # The injected fakes in _service() bypass this path.  A missing import here
    # once made every real start fail with "name 'os' is not defined".
    service = AutoReplyService(
        "tg", FakeSession(str(tmp_path)), settings=AutoReplySettings()
    )
    assert service.store is not None
    assert service.detector is not None


def test_self_test_replies_with_the_template_and_records_nothing(tmp_path):
    service, session, sender = _service(tmp_path, FakeDetector(""))
    service.handle_message(
        None, FakeEvent(session.jid, text="test auto reply", from_me=True)
    )
    assert _wait(lambda: len(sender.texts) == 1)
    assert sender.texts[0][1] == AutoReplySettings().ask_order_id
    assert service.store.get("tg", session.jid) == {}
    # An ordinary self-message is still ignored.
    service.handle_message(None, FakeEvent(session.jid, text="hello", from_me=True))
    time.sleep(0.05)
    assert len(sender.texts) == 1
    service.stop()


def test_per_account_marks_persist(tmp_path, monkeypatch):
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    added = api.set_auto_reply_account("tg", True)
    assert added["ok"] is True
    assert added["accounts"] == ["tg"]
    assert api.get_auto_reply_settings()["settings"]["accounts"] == ["tg"]
    removed = api.set_auto_reply_account("tg", False)
    assert removed["accounts"] == []


def test_neonize_listeners_are_additive():
    from whatsapp.neonize_client import NeonizeSession

    fake = NeonizeSession("tg", state_dir=os.getcwd())
    calls = []
    fake.store.ingest_message_event = lambda account, event: calls.append("storage")  # noqa: E731
    bot = lambda client, event: calls.append("bot")  # noqa: E731
    fake.add_message_listener(bot)
    fake._on_message(None, object())
    assert calls == ["storage", "bot"]
    fake.remove_message_listener(bot)
    calls.clear()
    fake._on_message(None, object())
    assert calls == ["storage"]


def test_start_auto_reply_uses_ticked_account_and_ignores_stale_mark(tmp_path, monkeypatch):
    import auto_reply.service as ar_service
    import main_web
    import whatsapp.neonize_client as neon

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    api.config["whatsapp_api"] = {
        "provider": "neonize",
        "accounts": [
            {"name": "tg", "label": "1", "enabled": True},
            {"name": "jeet", "label": "ac1", "enabled": False},
        ],
    }
    api.config["auto_reply"]["accounts"] = ["jeet"]

    class FakeStore:
        def get_account(self, name):
            return {"status": "WORKING"}

    class FakeSession:
        def __init__(self):
            self.logged_in = threading.Event()
            self.logged_in.set()
            self.store = FakeStore()

        def start(self):
            return None

        def wait_logged_in(self, timeout=3.0):
            return True

        def add_message_listener(self, listener):
            return None

        def remove_message_listener(self, listener):
            return None

    class FakeService:
        started = []

        def __init__(self, name, session, config=None, settings=None, logger=None):
            self.name = name
            self.replies_sent = 0
            self.pending = 0
            self.last_error = ""

        def start(self):
            FakeService.started.append(self.name)

        def stop(self):
            return None

    monkeypatch.setattr(neon, "get_session", lambda *a, **k: FakeSession())
    monkeypatch.setattr(ar_service, "AutoReplyService", FakeService)

    result = api.start_auto_reply()
    assert result["ok"] is True
    assert result["accounts"] == ["tg"]
    assert "tg" in api.get_auto_reply_settings()["settings"]["accounts"]
    assert api.get_auto_reply_status()["running"] is True
    api.stop_auto_reply()
    assert api.get_auto_reply_status()["running"] is False


def test_start_auto_reply_covers_every_ticked_account(tmp_path, monkeypatch):
    import auto_reply.service as ar_service
    import main_web
    import whatsapp.neonize_client as neon

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    api.config["whatsapp_api"] = {
        "provider": "neonize",
        "accounts": [
            {"name": "tg", "label": "1", "enabled": True},
            {"name": "hello", "label": "2", "enabled": True},
            {"name": "jeet", "label": "3", "enabled": False},
        ],
    }
    api.config["auto_reply"]["accounts"] = ["tg"]

    class Store:
        def get_account(self, name):
            return {"status": "WORKING"}

    class Session:
        def __init__(self):
            self.logged_in = threading.Event()
            self.logged_in.set()
            self.store = Store()

        def start(self):
            return None

        def add_message_listener(self, listener):
            return None

        def remove_message_listener(self, listener):
            return None

    class Service:
        def __init__(self, name, session, config=None, settings=None, logger=None):
            self.name = name
            self.replies_sent = 0
            self.pending = 0
            self.last_error = ""

        def start(self):
            return None

        def stop(self):
            return None

    monkeypatch.setattr(neon, "get_session", lambda *a, **k: Session())
    monkeypatch.setattr(ar_service, "AutoReplyService", Service)

    result = api.start_auto_reply()
    assert result["ok"] is True
    assert result["accounts"] == ["tg", "hello"]
    assert api.get_auto_reply_status()["accounts"] == ["hello", "tg"]
    api.stop_auto_reply()
    assert api.get_auto_reply_status()["running"] is False


def test_detector_returns_the_id_and_an_ok_flag(tmp_path):
    from auto_reply.detector import OrderIdDetector

    class Result:
        text = "Order ID: 3420026566347011"

    class Engine:
        def run_on_file(self, path):
            return Result()

    detector = OrderIdDetector(
        {"extraction": {"order_id_truncate_length": 0}},
        temp_dir=str(tmp_path), engine=Engine(),
    )
    assert detector.image_id(b"jpeg") == ("3420026566347011", True)


def test_detector_reports_a_failed_ocr(tmp_path):
    from auto_reply.detector import OrderIdDetector

    class Engine:
        def run_on_file(self, path):
            raise RuntimeError("lens down")

    detector = OrderIdDetector({}, temp_dir=str(tmp_path), engine=Engine())
    assert detector.image_id(b"jpeg") == ("", False)


# ---------------------------------------------------------------------------
# lifecycle — the bridge must start stopped, start once, stop at once
# ---------------------------------------------------------------------------
def _lifecycle_harness(tmp_path, monkeypatch):
    """An Api whose neonize session and auto-reply service are both fakes."""
    import auto_reply.service as ar_service
    import main_web
    import whatsapp.neonize_client as neon

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    api.config["whatsapp_api"] = {
        "provider": "neonize",
        "accounts": [{"name": "tg", "label": "1", "enabled": True}],
    }

    class FakeSession:
        def __init__(self):
            self.logged_in = threading.Event()
            self.logged_in.set()
            self.store = SimpleNamespace(
                get_account=lambda name: {"status": "WORKING"}
            )
            self.listeners = []

        def start(self):
            return None

        def add_message_listener(self, listener):
            if listener not in self.listeners:
                self.listeners.append(listener)

        def remove_message_listener(self, listener):
            if listener in self.listeners:
                self.listeners.remove(listener)

    class FakeService:
        instances = []

        def __init__(self, name, session, config=None, settings=None, logger=None):
            self.name = name
            self.session = session
            self.settings = settings
            self.replies_sent = 0
            self.pending = 0
            self.last_error = ""
            FakeService.instances.append(self)

        def start(self):
            self.session.add_message_listener(self)

        def stop(self):
            self.session.remove_message_listener(self)

        def update_settings(self, settings):
            self.settings = settings

    session = FakeSession()
    FakeService.instances = []
    monkeypatch.setattr(neon, "get_session", lambda *a, **k: session)
    monkeypatch.setattr(ar_service, "AutoReplyService", FakeService)
    return api, session, FakeService


def test_auto_reply_is_stopped_every_time_the_app_starts(tmp_path, monkeypatch):
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        'auto_reply:\n  enabled: true\n  accounts: ["tg"]\n', encoding="utf-8"
    )

    api = main_web.Api()

    assert api.get_auto_reply_settings()["settings"]["enabled"] is False
    assert api.get_auto_reply_status()["running"] is False
    saved = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "enabled: false" in saved
    # The account marks survive: only the running flag is reset.
    assert api.get_auto_reply_settings()["settings"]["accounts"] == ["tg"]


def test_starting_twice_attaches_one_listener_and_turns_the_flag_on(
    tmp_path, monkeypatch
):
    api, session, FakeService = _lifecycle_harness(tmp_path, monkeypatch)

    first = api.start_auto_reply()
    second = api.start_auto_reply()

    assert first["ok"] is True and second["ok"] is True
    assert second["accounts"] == ["tg"]
    assert len(FakeService.instances) == 1
    assert len(session.listeners) == 1
    assert api.get_auto_reply_settings()["settings"]["enabled"] is True


def test_stop_detaches_the_listener_and_turns_the_flag_off(tmp_path, monkeypatch):
    api, session, _FakeService = _lifecycle_harness(tmp_path, monkeypatch)

    api.start_auto_reply()
    assert len(session.listeners) == 1

    api.stop_auto_reply()

    assert session.listeners == []
    assert api.get_auto_reply_status()["running"] is False
    assert api.get_auto_reply_settings()["settings"]["enabled"] is False
    saved = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "enabled: false" in saved


def test_a_saved_change_reaches_a_service_that_is_already_listening(
    tmp_path, monkeypatch
):
    api, _session, FakeService = _lifecycle_harness(tmp_path, monkeypatch)
    api.start_auto_reply()

    result = api.save_auto_reply_settings({"ask_order_id": "Send the order id"})

    assert result["ok"] is True
    assert FakeService.instances[0].settings.ask_order_id == "Send the order id"


def test_saving_the_master_switch_off_stops_the_listeners(tmp_path, monkeypatch):
    api, session, _FakeService = _lifecycle_harness(tmp_path, monkeypatch)
    api.start_auto_reply()
    assert len(session.listeners) == 1

    result = api.save_auto_reply_settings({"enabled": False})

    assert result["ok"] is True
    assert api.get_auto_reply_status()["running"] is False
    assert session.listeners == []


# ---------------------------------------------------------------------------
# one order = one confirmation, and the multi-order note
# ---------------------------------------------------------------------------
class _ClaimDetector:
    """OCR double: every picture carries the scripted ids in turn."""

    def __init__(self, ids):
        self.ids = list(ids)
        self.calls = 0
        self.last_text = ""

    def text_has_id(self, text):
        return False

    def first_id_from_image(self, data):
        return self.image_id(data)[0]

    def image_id(self, data):
        self.calls += 1
        found = ""
        if self.ids:
            found = self.ids[min(self.calls - 1, len(self.ids) - 1)]
        self.last_text = found
        return (found, True) if found else ("", True)


def test_a_burst_of_photos_sends_only_one_confirmation(tmp_path):
    """The reported bug: 4 pictures -> 4 "Order confirmed" messages.

    The reply is delayed and the stored action only changes after the send, so
    the confirmation is claimed at decision time: the first photo gets it, the
    rest stay silent.
    """
    service, _session, sender = _service(
        tmp_path, _ClaimDetector(["342169589629518912"])
    )
    service.settings.require_frame_photo = False
    service.settings.send_order_id_first = False
    jid = JID("919876543210")
    for _ in range(4):
        service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: len(sender.texts) == 1)
    time.sleep(0.4)
    confirms = [t for _jid, t in sender.texts if "confirmed" in t.lower()]
    assert len(confirms) == 1
    service.stop()


def test_the_claim_is_released_after_the_send(tmp_path):
    store = AutoReplyStore(str(tmp_path / "ar.db"))
    assert store.claim_confirmation("tg", "jid", "3421") is True
    assert store.claim_confirmation("tg", "jid", "3421") is False
    store.record_reply("tg", "jid", CONFIRM, "3421")
    assert store.claim_confirmation("tg", "jid", "3421") is True


def test_a_second_order_id_confirms_too_and_carries_the_note(tmp_path):
    """Two order screenshots -> both confirmed, and the chat gets the note.

    A genuinely SECOND id is a different order, so it gets its own
    confirmation; the note is what tells the seller (and the customer) that
    this chat carried two orders.
    """
    service, _session, sender = _service(
        tmp_path, _ClaimDetector(["342169589629518912", "342169589629518913"])
    )
    service.settings.require_frame_photo = False
    service.settings.send_order_id_first = False
    jid = JID("919876543210")
    service.handle_message(None, FakeEvent(jid, image=True))
    service.handle_message(None, FakeEvent(jid, image=True))
    assert _wait(lambda: service.replies_sent >= 2)
    time.sleep(0.4)
    texts = [t for _jid, t in sender.texts if t.strip()]
    confirms = [t for t in texts if "confirmed" in t.lower()]
    assert len(confirms) == 2
    assert "2 orders" in confirms[-1]


def test_brain_keeps_the_note_off_a_single_order_chat():
    decision = decide(
        scope_allowed=True, has_id=True, has_media=True,
        order_id="3421", state={"has_frame": 1},
        settings=AutoReplySettings(), order_ids=["3421"],
    )
    assert decision.action == CONFIRM
    assert "orders" not in decision.text


def test_brain_stays_silent_when_the_confirmation_is_already_claimed():
    decision = decide(
        scope_allowed=True, has_id=True, has_media=True,
        order_id="3421", state={"has_frame": 1},
        settings=AutoReplySettings(),
        claim_confirmation=lambda oid: False,
    )
    assert decision.action == NONE
    assert decision.reason == "already_confirming"


def test_a_stale_claim_is_reclaimed_after_a_restart(tmp_path):
    """A confirmation whose send died with the app must not silence the chat.

    The claim is stamped with the time it was taken; once it is older than the
    send delay the next decision reclaims it, so a restart mid-send costs one
    delayed confirmation instead of none.
    """
    store = AutoReplyStore(str(tmp_path / "ar.db"))
    assert store.claim_confirmation("tg", "jid", "3421") is True
    assert store.claim_confirmation("tg", "jid", "3421") is False
    # Age the claim beyond the reclaim window and try again.
    with store._connect() as con:
        con.execute(
            "UPDATE chats SET updated_at = updated_at - 600 "
            "WHERE account='tg' AND chat_jid='jid'"
        )
    assert store.claim_confirmation("tg", "jid", "3421") is True


def test_a_fresh_claim_is_never_reclaimed(tmp_path):
    """Within the window the claim holds, even for a different id."""
    store = AutoReplyStore(str(tmp_path / "ar.db"))
    assert store.claim_confirmation("tg", "jid", "3421") is True
    assert store.claim_confirmation("tg", "jid", "9999") is False


def test_the_photos_chat_waits_for_the_id_screenshot(tmp_path):
    """Photos first, id later: the ask waits the longer patience window."""
    service, _session, sender = _service(tmp_path, FakeDetector(""))
    service.settings.order_wait_seconds = 0.6
    service.settings.ask_wait_seconds = 0.1
    service.settings.photos_wait_for_id = True
    service.handle_message(None, FakeEvent(JID("919876543210"), image=True))
    assert not _wait(lambda: len(sender.texts) == 1, timeout=0.35)
    assert _wait(lambda: len(sender.texts) == 1, timeout=4.0)
    assert "18 digit" in sender.texts[0][1]
    service.stop()
