"""The decision engine: turn one incoming message into zero or one reply.

Pure logic — no I/O, no sockets, no OCR.  Everything it needs is passed in, so
``tests/test_auto_reply.py`` can enumerate every branch in milliseconds.

Order of checks matters: an id always wins over "ask again", and a chat that
already got the ask template is never asked twice.  Guardrails (cap + cooldown)
apply to the *ask* path only — a confirmation is short and useful.

A confirmation needs **both** halves of the order: the id the screenshot shows
and the product / frame photo the customer sends.  An id on its own is held
(:data:`HOLD`, no message) until that photo arrives, so the bot never confirms
an order whose frame was still on its way.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Dict

ASK = "ask"
CONFIRM = "confirm"
HOLD = "hold"
INTENT = "intent"
REJECT = "reject"
NONE = "none"

#: Map an intent's reply slot to the corresponding settings field.
_INTENT_TEMPLATE = {
    "ack": "ack_sent",
    "price": "price_reply",
    "delivery": "delivery_reply",
    "thanks": "thanks_reply",
}


@dataclass
class Decision:
    action: str
    text: str = ""
    image: str = ""
    image_caption: str = ""
    order_id: str = ""
    reason: str = ""


def _confirm_text(settings: Any, order_ids: Any = None) -> str:
    """The confirmation text: the plain line, plus a note on a multi-order chat.

    A chat that carried **two or more distinct order ids** gets every id
    confirmed (the seller sends the ids himself), so the customer also gets one
    short note saying how many orders that was.  A single id gets the plain
    confirmation.
    """
    base = str(getattr(settings, "order_confirmed", "") or "").strip()
    keys = [str(v or "").strip() for v in (order_ids or [])]
    keys = [v for v in dict.fromkeys(keys) if v]
    note = str(getattr(settings, "multi_order_note", "") or "").strip()
    if len(keys) < 2 or not note:
        return base
    return (base + "\n" + note.format(count=len(keys))).strip()


def _usable(settings: Any, field: str) -> str:
    """A configured image path only when the file is really on disk.

    The shipped config pointed the example pictures at a ``Downloads`` folder
    that did not exist on every PC: a send then failed with "No such file or
    directory" and the customer got NOTHING — not even the text template.
    A missing picture must degrade to a text-only reply, never to silence.
    """
    path = str(getattr(settings, field, "") or "").strip()
    if path and os.path.isfile(path):
        return path
    return ""


def decide(
    *,
    scope_allowed: bool,
    has_id: bool,
    has_media: bool,
    order_id: str,
    state: Dict[str, Any],
    settings: Any,
    customer: str = "",
    now: float | None = None,
    intent: Any = None,
    has_text: bool = False,
    typed_id: bool = False,
    is_frame_photo: bool = False,
    claim_confirmation: Any = None,
    order_ids: Any = None,
) -> Decision:
    """Return exactly one decision for one incoming message.

    ``claim_confirmation`` (callable ``order_id -> bool``) reserves the chat's
    single confirmation at decision time and returns False when it is already
    reserved, so a burst of photos can never send several confirmations.
    ``order_ids`` lists the distinct ids this chat's screenshots carried: two or
    more of them means the seller gets every id confirmed plus a short note.
    """
    if not scope_allowed:
        return Decision(NONE, reason="scope")

    order_id = str(order_id or "").strip()
    require_frame = bool(getattr(settings, "require_frame_photo", True))
    has_frame = bool(state.get("has_frame"))
    confirmed = str(state.get("last_action") or "") == CONFIRM
    if has_id:
        same_id = str(state.get("order_id") or "") == order_id
        if confirmed and same_id:
            return Decision(NONE, reason="already_confirmed", order_id=order_id)
        if has_frame or not require_frame:
            if claim_confirmation is not None and not claim_confirmation(order_id):
                return Decision(NONE, reason="already_confirming", order_id=order_id)
            return Decision(
                CONFIRM,
                text=_confirm_text(settings, order_ids),
                order_id=order_id,
                reason="order_id_found",
            )
        return Decision(HOLD, order_id=order_id, reason="awaiting_frame_photo")

    # Typed digits are NEVER accepted as an order id - only a screenshot is.
    # Reject immediately with the example image + caption, no wait.
    if typed_id:
        # A missing example picture must never kill the reject either: the
        # caption alone still tells the customer what to send.
        image = ""
        configured = str(
            getattr(settings, "example_reject_image", "") or ""
        ).strip()
        if configured and os.path.isfile(configured):
            image = configured
        caption = str(getattr(settings, "reject_caption", "") or "")
        return Decision(
            REJECT,
            # The shipped default carries no example picture, so the caption
            # goes out as a plain text: a customer who typed the id must always
            # be told to send the screenshot, never be left unanswered.
            text="" if image else caption,
            image=image,
            image_caption=caption,
            reason="typed_order_id",
        )

    # The frame photo after the held id is a confirmation, not a chat: it must
    # be decided BEFORE any intent, or a caption like "done" on the photo would
    # answer with a generic ack and the held order would never confirm.
    pending_id = str(state.get("order_id") or "").strip()
    if is_frame_photo and bool(state.get("pending_confirm")) and pending_id:
        if claim_confirmation is not None and not claim_confirmation(pending_id):
            return Decision(
                NONE, reason="already_confirming", order_id=pending_id
            )
        return Decision(
            CONFIRM,
            text=_confirm_text(settings, order_ids),
            order_id=pending_id,
            reason="frame_photo_after_id",
        )

    # Optional semantic layer: a recognised intent answers with its own fixed
    # template; an unrecognised *text* is deliberately left unanswered — the
    # bot replies to a few things, not everything.  A photo with no text keeps
    # the original "send your order id" behaviour.
    if intent is not None and getattr(intent, "intent", ""):
        action = str(getattr(intent, "action") or "")
        if action == "ask":
            return Decision(
                ASK,
                text=str(getattr(settings, "ask_order_id", "") or ""),
                image=_usable(settings, "example_image"),
                reason="intent:ask_order_id",
            )
        field = _INTENT_TEMPLATE.get(action)
        if field:
            return Decision(
                INTENT,
                text=str(getattr(settings, field, "") or ""),
                reason="intent:%s" % getattr(intent, "intent"),
            )
    if intent is not None and has_text:
        return Decision(NONE, reason="unknown_intent")

    if str(state.get("order_id") or "").strip() and confirmed:
        return Decision(NONE, reason="already_confirmed")

    # (pending_id was resolved before the intent block — same value here.)
    # Waiting for that photo: never ask for an id the customer already sent.
    # (The service arms the second-template reminder for this state: a photo
    # that never arrives still gets one polite nudge after the window.)
    if bool(state.get("pending_confirm")) and pending_id:
        return Decision(
            NONE, reason="awaiting_frame_photo", order_id=pending_id
        )

    if not has_media and not bool(getattr(settings, "ask_on_text_only", True)):
        return Decision(NONE, reason="no_media")
    if str(state.get("last_action") or "") == ASK:
        return Decision(NONE, reason="already_asked")
    if int(state.get("reply_count") or 0) >= int(
        getattr(settings, "max_replies_per_chat", 3)
    ):
        return Decision(NONE, reason="cap")

    current = time.time() if now is None else now
    last = float(state.get("last_reply_at") or 0)
    cooldown = float(getattr(settings, "cooldown_seconds", 300))
    if last and current - last < cooldown:
        return Decision(NONE, reason="cooldown")

    return Decision(
        ASK,
        text=str(getattr(settings, "ask_order_id", "") or ""),
        image=_usable(settings, "example_image"),
        reason="photos_without_id" if has_media else "no_id",
    )
