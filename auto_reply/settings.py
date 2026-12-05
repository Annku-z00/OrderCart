"""Persisted settings for the auto-reply feature.

Every knob lives under the ``auto_reply`` key of ``config.yaml``.  The class is
a plain dataclass with no imports from the GUI or the WhatsApp transport, so it
can be built from a dict in a test in milliseconds.

Business rule (do not "simplify" it away)
----------------------------------------
The linked WhatsApp number is *dedicated to this business*.  A message from a
plain phone-number chat is a customer and gets the templates.  A message from
a chat that has a **saved name** is somebody else — no reply.  A chat named
after an **internal order id** is deliberately silent for now; a separate rule
will be added later.  See :mod:`auto_reply.scope`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict


@dataclass
class AutoReplySettings:
    enabled: bool = False

    # Reply templates.  {name} / {order_id} / {customer} are substituted by
    # auto_reply.templates; unknown placeholders are left untouched.
    ask_order_id: str = (
        "👉After  order on Meesho please send details with in 30 minutes 🚨\n"
        "👉please Send 18 digit order ID number Screenshot.\n"
        "\n"
        "\n"
        "👉मीशो पर ऑर्डर देने के बाद कृपया 30 मिनट के अंदर विवरण भेजें\n"
        "\n"
        "👉कृपया 18 अंकों का ऑर्डर आईडी नंबर स्क्रीनशॉट भेजें।\n"
        "\n"
        "📌 Please do not call just message only.\n"
        "We will reply 1-3 hours ✅️\n"
        "Thanks 😊"
    )
    #: The SECOND template: when the customer never answers the first ask
    #: (no order-id screenshot, no frame photo) within ``remind_after_seconds``,
    #: this goes out once as the nudge — with the example picture.
    remind_order_id: str = (
        "👉Please send 18 digit order ID number Screenshot.\n"
        "\n"
        "👉कृपया 18 अंकों का ऑर्डर आईडी नंबर स्क्रीनशॉट भेजें।\n"
        "\n"
        "📌 Example screenshot attached — please do not call just message only.\n"
        "Thanks 😊"
    )
    order_confirmed: str = "Order confirmed ✅ Thank you!"
    #: A chat that shows **two or more distinct order ids** is confirmed once
    #: with every id (and the seller reads the names / which order is which).
    #: The old "2+ ids -> confirm with the customer's name" rule is retired.
    multi_order_note: str = (
        "✅ Note: you have sent {count} orders.\n"
        "Both order ids are confirmed above.\n"
        "Thanks 😊"
    )
    #: Paste the id the OCR read into the chat before the confirmation, so the
    #: customer (and the seller) can see exactly which order was read.
    send_order_id_first: bool = True
    #: A confirmation needs both halves of the order: the id screenshot **and**
    #: the product / frame photo.  With this on, an id on its own is held until
    #: that photo arrives.
    require_frame_photo: bool = True

    # A typed order id is never accepted — only a screenshot counts.  When a
    # customer types digits, send this example image with the caption below.
    example_reject_image: str = ""
    reject_caption: str = "Please send order id number screenshot"

    # Optional semantic intent layer (see intent.py).  Disabled by default:
    # the shipped brain is the fixed rule set; enable this when a backend has
    # been chosen.  With no backend installed the keyword fallback is used.
    intent_enabled: bool = False
    intent_model: str = "paraphrase-multilingual-MiniLM-L12-v2"
    intent_threshold: float = 0.55
    ack_sent: str = "Got it — checking your order, thanks!"
    price_reply: str = (
        "The price is as shown on your Meesho order screen — please send its screenshot."
    )
    delivery_reply: str = (
        "Delivery details are on your Meesho order screen — please share its screenshot."
    )
    thanks_reply: str = "You're welcome! 😊"

    # Human-like timing.  Most replies land in [min, max]; a configurable
    # fraction are delayed up to long_delay_max_seconds.
    min_delay_seconds: float = 4.0
    max_delay_seconds: float = 20.0
    long_delay_chance: float = 0.25
    long_delay_max_seconds: float = 30.0
    gap_after_text_seconds: float = 1.2

    # Guardrails — a bot that nags is worse than no bot.
    max_replies_per_chat: int = 3
    cooldown_seconds: float = 300.0
    ask_on_text_only: bool = True
    #: Wait this long for a possible order screenshot before asking.  Any new
    #: message cancels the pending ask while we check it, so a screenshot sent
    #: in the last second still wins.
    ask_wait_seconds: float = 30.0
    #: After the first ask goes out, wait this long before the SECOND template
    #: (``remind_order_id``) nudges a customer who still sent nothing.  0 = off.
    remind_after_seconds: float = 120.0
    #: How long a chat with product photos but **no** order id waits before the
    #: ask goes out.  The screenshot may still be on its way (the customer sends
    #: the photos first), so this is a patience window, not a prompt: a longer
    #: value only delays the ask, a shorter one risks asking for an id the
    #: customer is about to send.
    order_wait_seconds: float = 60.0
    #: When on, the ask always waits ``max(ask_wait_seconds,
    #: order_wait_seconds)`` — the longer of the two windows.  This is what
    #: gives a customer who sends the product photos first the minute of
    #: patience the seller wants before being asked for the id screenshot.
    photos_wait_for_id: bool = True

    # Scope switches (normally leave both off — see the module docstring).
    reply_to_named_contacts: bool = False
    reply_to_internal_ids: bool = False
    #: The seller's own order chats (a purely numeric saved name such as
    #: ``12988``, ``8567`` or ``1244.2343``) are answered by default.  A chat
    #: saved under a person's name, and a chat with no saved name at all, are
    #: never answered.
    reply_to_numeric_names: bool = True

    # Optional example image shown with the "ask" template.  Empty = text only.
    example_image: str = ""

    # Per-account overrides are not supported yet; one setting for all.
    accounts: list = field(default_factory=list)

    # ------------------------------------------------------------------
    @classmethod
    def from_config(cls, config: Any = None) -> "AutoReplySettings":
        """Build settings from the ``auto_reply`` section of the app config."""
        raw: Dict[str, Any] = {}
        if isinstance(config, dict):
            section = config.get("auto_reply")
            if isinstance(section, dict):
                raw = section
        known = {key: raw[key] for key in cls._keys() if key in raw}
        obj = cls(**known)
        obj.validate()
        return obj

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def _keys(cls) -> tuple:
        return tuple(cls.__dataclass_fields__.keys())

    def validate(self) -> None:
        """Clamp bad values instead of letting a typo freeze the bot."""
        self.min_delay_seconds = _num(self.min_delay_seconds, 0.0, 0.0, 120.0)
        self.max_delay_seconds = _num(self.max_delay_seconds, 20.0, 0.0, 120.0)
        if self.max_delay_seconds < self.min_delay_seconds:
            self.max_delay_seconds = self.min_delay_seconds
        self.long_delay_chance = _num(self.long_delay_chance, 0.25, 0.0, 1.0)
        self.long_delay_max_seconds = _num(
            self.long_delay_max_seconds, 30.0, self.max_delay_seconds, 300.0
        )
        self.gap_after_text_seconds = _num(
            self.gap_after_text_seconds, 1.2, 0.0, 30.0
        )
        self.max_replies_per_chat = int(
            _num(self.max_replies_per_chat, 3, 1, 20)
        )
        self.cooldown_seconds = _num(self.cooldown_seconds, 300.0, 0.0, 86400.0)
        self.ask_wait_seconds = _num(self.ask_wait_seconds, 30.0, 0.0, 3600.0)
        self.order_wait_seconds = _num(self.order_wait_seconds, 60.0, 0.0, 3600.0)
        self.remind_after_seconds = _num(self.remind_after_seconds, 120.0, 0.0, 3600.0)
        self.photos_wait_for_id = bool(self.photos_wait_for_id)
        self.intent_threshold = _num(self.intent_threshold, 0.55, 0.0, 1.0)
        for field_name, default in (
            ("ack_sent", AutoReplySettings.ack_sent),
            ("price_reply", AutoReplySettings.price_reply),
            ("delivery_reply", AutoReplySettings.delivery_reply),
            ("thanks_reply", AutoReplySettings.thanks_reply),
        ):
            if not str(getattr(self, field_name) or "").strip():
                setattr(self, field_name, default)
        if not str(self.ask_order_id or "").strip():
            self.ask_order_id = AutoReplySettings.ask_order_id
        if not str(self.order_confirmed or "").strip():
            self.order_confirmed = AutoReplySettings.order_confirmed
        if not str(self.reject_caption or "").strip():
            self.reject_caption = AutoReplySettings.reject_caption
        self.send_order_id_first = bool(self.send_order_id_first)
        self.require_frame_photo = bool(self.require_frame_photo)


def _num(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))
