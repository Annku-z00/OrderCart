"""Decide *which* chats the auto-reply is allowed to touch.

This is the highest-risk part of the feature — a wrong answer here sends a
message to the wrong person.  Keep the rules explicit and test every branch in
``tests/test_auto_reply.py``.

The business WhatsApp is dedicated to order collection:

* a plain **phone-number** chat is a customer → the bot may reply;
* a chat whose saved name is a **numeric name** (``12988``, ``8567``, or a
  numeric pair joined with dots / spaces / commas / dashes such as
  ``1244.2343``) is the seller's own order chat → the bot replies;
* a chat saved under a **person's name** ("Ravi", "Mom") is somebody else →
  never reply;
* groups and the seller's own messages are always ignored.
"""

from __future__ import annotations

from typing import Any, List

PHONE = "phone"
INTERNAL_ID = "internal_id"
NUMERIC = "numeric"
NAMED = "named"
GROUP = "group"
SELF = "self"
UNKNOWN = "unknown"

#: Internal ids in OrderCart are 4–6 digits (see core/orchestrator.py).
_INTERNAL_ID_MIN = 4
_INTERNAL_ID_MAX = 6

#: Separators the seller uses inside a numeric chat name: ``1244.2343``,
#: ``16888 .16889``, ``1234, 5678``.  A dot is NOT a thousands separator here:
#: every part is its own group of digits.
_NUMERIC_SEPARATORS = ". ,/-_\t"


def _numeric_groups(name: str) -> List[str]:
    """The digit groups of a saved name, or [] when it is not purely numeric."""
    text = str(name or "").strip()
    if not text:
        return []
    for char in _NUMERIC_SEPARATORS:
        text = text.replace(char, " ")
    groups = [part for part in text.split() if part]
    if not groups:
        return []
    for group in groups:
        if not group.isdigit():
            return []
    return groups


def classify_chat(
    chat_jid: Any,
    contact_name: Any = "",
    own_jid: Any = "",
    from_me: bool = False,
) -> str:
    """Return one of the scope constants above.  Pure function — no I/O."""
    if from_me:
        return SELF
    jid = _as_jid(chat_jid)
    if not jid:
        return UNKNOWN
    if jid.endswith("@g.us"):
        return GROUP
    own = _as_jid(own_jid)
    if own and jid == own:
        return SELF

    name = str(contact_name or "").strip()
    if name:
        groups = _numeric_groups(name)
        if groups:
            # A purely numeric saved name is the seller's own order chat: one
            # internal id (``12988``, ``8567``) or several joined with dots
            # (``1244.2343``).  This is who the bot answers.
            return NUMERIC
        return NAMED

    # No saved name: the JID itself is the phone number.  WhatsApp personal
    # accounts use 9–15 digit numbers; LIDs are opaque but are still one-to-one
    # chats without a saved name, so they fall through to UNKNOWN rather than
    # being guessed at.
    user = jid.split("@", 1)[0].split(":", 1)[0]
    if user.isdigit() and len(user) >= 9:
        return PHONE
    return UNKNOWN


def _as_jid(value: Any) -> str:
    """Accept a JID object or an already-formatted string (tests use both)."""
    user = str(getattr(value, "User", "") or "")
    server = str(getattr(value, "Server", "") or "")
    if user and server:
        return "%s@%s" % (user, server)
    return str(value or "").strip()


def is_allowed(scope: str, settings: Any) -> bool:
    """Whether ``settings`` permits a reply in a chat of this scope."""
    if scope == PHONE:
        return True
    if scope == NUMERIC:
        # The seller's own order chats.  Off by default: turning this on is the
        # explicit "answer the numeric chats too" switch.
        return bool(getattr(settings, "reply_to_numeric_names", True))
    if scope == INTERNAL_ID:
        return bool(getattr(settings, "reply_to_internal_ids", False))
    if scope == NAMED:
        return bool(getattr(settings, "reply_to_named_contacts", False))
    return False
