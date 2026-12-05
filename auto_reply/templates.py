"""Reply templates and the one substitution rule they all share.

Only ``{name}``, ``{customer}`` and ``{order_id}`` are replaced.  Anything else
is left exactly as typed so a seller can paste a phone number with braces in it
without the bot mangling it.  Text is inserted with ``str.replace`` — never
``str.format`` in the app path — because a customer name can contain braces.
"""

from __future__ import annotations

import re
from typing import Any, Dict

_KEYS = ("name", "customer", "order_id")
_PLACEHOLDER = re.compile(r"\{(name|customer|order_id)\}")

ASK_ORDER_ID = (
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
ORDER_CONFIRMED = "Order confirmed ✅ Thank you!"


def render(template: Any, context: Dict[str, Any] | None = None) -> str:
    """Fill known placeholders in ``template``; leave all other text alone."""
    text = str(template or "")
    values = context or {}
    for key in _KEYS:
        text = text.replace("{%s}" % key, str(values.get(key) or ""))
    return text


def strip_unknown(text: Any) -> str:
    """Remove unknown ``{...}`` groups (used only by the settings editor)."""
    return _PLACEHOLDER.sub(lambda m: m.group(0), str(text or ""))
