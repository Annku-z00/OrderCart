"""
msguard/nettime.py
==================

"Now" for a licensed app, without trusting the PC's clock.

An expiry check against ``datetime.now()`` is only as good as the clock the
customer can change from the taskbar.  Two cheap defences, both here:

1. **Network time** - one ``HEAD`` to a well-known host and the ``Date``
   response header, which is UTC and set by the server.  ``urllib`` alone, no
   ``ntplib``, no socket juggling, ~100 ms.  A host that is unreachable simply
   returns ``None``.
2. **Monotonic memory** - the activation store remembers the latest time this
   machine has ever proved (network time included).
   :func:`rollback_detected` reports a clock that has been turned back past it,
   which is what a customer does to dodge an expiry.

The network answer is *never* required: an offline PC still runs (the app is a
desktop tool that must work on a shop laptop with no internet), it just cannot
prove the time and says so through ``source``.
"""

from __future__ import annotations

import email.utils
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple

#: The host asked for a ``Date`` header.  GitHub answers ``HEAD`` with 200 and
#: is what the app already talks to, so no new domain appears in a firewall.
DEFAULT_TIME_URL = "https://api.github.com/"

#: Seconds before a network clock probe gives up (start-up must not stall).
DEFAULT_TIMEOUT = 4.0

#: How far back the clock may move before it counts as tampering.
ROLLBACK_TOLERANCE_HOURS = 24

#: A fetch signature: ``(url, timeout) -> (status, headers)``.
Fetcher = Callable[[str, float], Tuple[int, Dict[str, str]]]


def utc_now() -> datetime:
    """This machine's clock, in UTC (aware)."""
    return datetime.now(timezone.utc)


def parse_http_date(value: str) -> Optional[datetime]:
    """``Wed, 10 Nov 2026 11:17:32 GMT`` -> an aware UTC ``datetime``."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except Exception:
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _default_fetch(url: str, timeout: float) -> Tuple[int, Dict[str, str]]:
    """One HTTP request; returns ``(status, headers)`` and may raise."""
    import urllib.request  # lazy: importing this module must stay free

    request = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": "msguard/1", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status = int(getattr(response, "status", 200) or 200)
        headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
    return status, headers


def network_time(
    url: str = DEFAULT_TIME_URL,
    timeout: float = DEFAULT_TIMEOUT,
    fetch: Optional[Fetcher] = None,
) -> Optional[datetime]:
    """UTC time according to a server's ``Date`` header (``None`` offline)."""
    getter = fetch or _default_fetch
    try:
        status, headers = getter(url, timeout)
    except Exception:
        return None
    if status and status >= 400:
        return None
    return parse_http_date(str(headers.get("date", "")))


def current_time(
    url: str = DEFAULT_TIME_URL,
    timeout: float = DEFAULT_TIMEOUT,
    fetch: Optional[Fetcher] = None,
    allow_network: bool = True,
) -> Dict[str, Any]:
    """Best-effort "now": ``{"now", "source", "network"}``.

    ``source`` is ``"network"`` when a server answered and ``"local"`` when the
    machine had to be trusted, which is what the app logs and what the licence
    screen shows next to the days-left counter.
    """
    if allow_network:
        found = network_time(url, timeout, fetch)
        if found is not None:
            return {"now": found, "source": "network", "network": True}
    return {"now": utc_now(), "source": "local", "network": False}


def today_from(value: Optional[datetime] = None) -> date:
    """The UTC date of ``value`` (default: this machine's clock)."""
    return (value or utc_now()).date()


def rollback_detected(
    last_seen: Optional[str],
    now: Optional[datetime] = None,
    tolerance_hours: int = ROLLBACK_TOLERANCE_HOURS,
) -> bool:
    """True when the clock is now *before* a time this PC already proved.

    The tolerance is a day: a time-zone edge or a laptop that slept across a
    DST change is normal; a jump back of a month is not.
    """
    text = str(last_seen or "").strip()
    if not text:
        return False
    try:
        previous = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return False
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current < previous - timedelta(hours=max(0, int(tolerance_hours)))


def stamp(value: Optional[datetime] = None) -> str:
    """ISO-8601 UTC with a ``Z`` - the form stored in the activation record."""
    moment = value or utc_now()
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_stamp(value: Optional[str]) -> Optional[datetime]:
    """Read a stamp written by :func:`stamp` (``None`` when unreadable)."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def latest(first: Optional[str], second: Optional[str]) -> Optional[str]:
    """The later of two stamps, keeping whichever parses (``None`` if neither)."""
    moments = [moment for moment in (parse_stamp(first), parse_stamp(second)) if moment]
    if not moments:
        return None
    return stamp(max(moments))


def monotonic_seconds() -> float:
    """``time.monotonic`` - for intervals that must ignore clock changes."""
    return time.monotonic()
