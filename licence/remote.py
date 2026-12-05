"""
licence/remote.py
=================

The **online** half of the licence check: fetch the signed ledger the seller
publishes through git, so a revoke / restore / extend reaches the customer
without shipping a new build.

Where the ledger lives
----------------------
KeyMaker commits ``keymaker/licenses.json``; GitHub then serves it raw::

    https://raw.githubusercontent.com/<repo>/<branch>/keymaker/licenses.json

That URL is public, needs no token, and is a plain ``GET`` (no git binary), so
it works on a customer PC that never installed git.  ``LICENCE_LEDGER_URL`` in
this module is the fallback when ``config.yaml`` does not name one.

Why the raw host is *not* the route that is fetched
---------------------------------------------------
``raw.githubusercontent.com`` is behind Fastly and answers every file with
``Cache-Control: max-age=300``.  It also **ignores the query string** and
normalises the path when it builds its cache key, so neither ``?v=<ns>`` nor
``/./`` can talk it into reading the file again - measured on the live ledger:
a brand-new ``?v=<uuid>`` still came back ``X-Cache: HIT`` with the same
``Source-Age`` as the plain URL.  A ledger published seconds ago was therefore
served as the copy from *before* the key existed, and a **revocation** kept
working for five minutes, which is the reported bug *and* a security hole.

So the ledger is fetched through the **GitHub contents API**
(:func:`api_url`), which is answered by the origin instead of a shared edge
cache: ``GET /repos/<repo>/contents/<path>?ref=<branch>`` with
``Accept: application/vnd.github.raw`` returns the file bytes, and the same
value the repository serves right now.  The raw URL is kept as the **fallback**
- a JSON mirror configured in ``config.yaml``, an exhausted API quota, or a
host that is not GitHub at all still gets a working (if possibly stale) copy,
and only then does :func:`bust_cache` matter.

Offline behaviour
-----------------
``urllib`` is imported *inside* :func:`fetch_document` so importing this
module costs nothing at window start-up (see
``tests/test_startup_lazy_imports.py``).  Every failure returns a small dict
with ``ok: False`` and never raises — the caller decides what to do, and the
activation screen stays usable without internet.

``offline`` means *the network is down*.  A **404** is deliberately **not**
offline: it says the seller has not published a ledger yet (or the URL is
wrong), which the verifier must treat as "cannot prove this licence" rather
than as an outage it can paper over with the offline grace window.

The fetched bytes are *not* trusted here: :mod:`licence.verifier` checks the
Ed25519 signature over them.  This module only fetches and parses.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, Optional, Tuple

#: Where the published ledger normally lives (same repo the updater uses).
DEFAULT_REPO = "Annku-z00/OrderCart"
DEFAULT_BRANCH = "main"
DEFAULT_LEDGER_PATH = "keymaker/licenses.json"

RAW_URL = (
    "https://raw.githubusercontent.com/{repo}/{branch}/{path}"
)

#: The host :func:`api_url` can translate (:data:`RAW_URL` builds its URLs).
RAW_HOST = "https://raw.githubusercontent.com/"

#: The GitHub contents API - the route that is **not** answered from a shared
#: edge cache, and therefore the route that sees a fresh publish at once.
API_BASE = "https://api.github.com/repos"

#: The media type that makes the contents API return the file bytes, not a
#: JSON envelope with the content base64-encoded inside it.
API_RAW_ACCEPT = "application/vnd.github.raw"

#: Pinned so a future API default cannot silently change the answer shape.
API_VERSION = "2022-11-28"

#: Reading the answer is bounded so a slow link cannot freeze the UI.
DEFAULT_TIMEOUT = 10.0
_MAX_BYTES = 2 * 1024 * 1024

#: The query parameter :func:`bust_cache` adds.  It is only a best-effort
#: second line of defence: GitHub's raw host ignores it (see the module
#: docstring), but a self-hosted mirror may not.
CACHE_BUST_PARAM = "v"

#: The last cache key handed out.  ``time.time_ns()`` can return the same value
#: for two calls in a row (Windows clocks tick in ~100 ns steps, and two checks
#: can be closer than that), and a repeated key would be answered from the very
#: cache entry the second call is trying to escape.
_last_stamp = 0


def _next_stamp() -> int:
    """A strictly increasing nanosecond stamp."""
    global _last_stamp
    now = time.time_ns()
    _last_stamp = now if now > _last_stamp else _last_stamp + 1
    return _last_stamp


#: ``Fetcher(url, timeout) -> (status, body_bytes)`` — injectable for tests.
Fetcher = Callable[[str, float], Tuple[int, bytes]]


def ledger_url(
    repo: Optional[str] = None,
    branch: Optional[str] = None,
    path: Optional[str] = None,
) -> str:
    """The raw GitHub URL of the published ledger."""
    repo = (repo or DEFAULT_REPO).strip().strip("/") or DEFAULT_REPO
    branch = (branch or DEFAULT_BRANCH).strip() or DEFAULT_BRANCH
    path = (path or DEFAULT_LEDGER_PATH).strip().lstrip("/") or DEFAULT_LEDGER_PATH
    return RAW_URL.format(repo=repo, branch=branch, path=path)


def bust_cache(url: str, stamp: Optional[float] = None) -> str:
    """Add a unique query parameter, so a query-aware cache must re-read.

    This is the **second** line of defence, not the first: GitHub's raw host
    ignores the query string when it builds its cache key (measured: a
    brand-new ``?v=<uuid>`` still answered ``X-Cache: HIT`` with the same
    ``Source-Age``), which is why the ledger is normally fetched through the
    contents API instead (:func:`api_url`).  The parameter still helps on a
    mirror or self-hosted host that *does* keep the query string in its cache
    key, and it costs nothing here.

    Only the *fetch* is busted: :func:`ledger_url` (what the config, the log
    and the tests see) stays canonical.  ``stamp`` is injectable so a test can
    pin the value; otherwise the current time in nanoseconds is used, which is
    a new value for every call (a millisecond stamp could repeat when the UI
    fires two checks back to back).
    """
    target = str(url or "").strip()
    if not target:
        return target
    value = _next_stamp() if stamp is None else int(stamp * 1_000_000_000)
    joiner = "&" if "?" in target else "?"
    return f"{target}{joiner}{CACHE_BUST_PARAM}={value}"


def api_url(url: str) -> Optional[str]:
    """The GitHub contents-API twin of a raw ledger URL (``None`` for others).

    ``https://raw.githubusercontent.com/<owner>/<repo>/<branch>/<path>`` becomes
    ``https://api.github.com/repos/<owner>/<repo>/contents/<path>?ref=<branch>``.

    The API answer is **not** served from a shared edge cache, so a ledger the
    seller pushed a second ago is the one this returns; the raw host would keep
    handing out the previous copy for five minutes (see the module docstring).
    ``None`` means "no translation possible, fetch the URL as it stands": a
    mirror in ``config.yaml``, a local file, or any other host.

    A branch name that itself contains a ``/`` cannot be told apart from the
    start of the path by string parsing; the translation is then wrong and the
    raw fallback still delivers a (possibly stale) ledger.  Keeping the shipped
    ``main`` branch free of slashes is the simple fix if that ever matters.
    """
    target = str(url or "").strip()
    if not target.lower().startswith(RAW_HOST.lower()):
        return None
    rest = target[len(RAW_HOST) :].split("?", 1)[0].split("#", 1)[0]
    parts = [part for part in rest.split("/") if part]
    if len(parts) < 4:
        return None
    repo = f"{parts[0]}/{parts[1]}"
    branch = parts[2]
    path = "/".join(parts[3:])
    return f"{API_BASE}/{repo}/contents/{path}?ref={branch}"


def _default_fetch(url: str, timeout: float) -> Tuple[int, bytes]:
    """One ledger download; returns ``(status, body)``.

    Raises only when the **network** fails (DNS, refused, TLS, timeout).  A
    server that *answers* with 404 / 500 comes back as a status tuple, because
    the difference matters: ``fetch_document`` turns a status into
    ``offline: False`` and the verifier then refuses the licence, while an
    exception becomes ``offline: True`` and the offline-grace path keeps a
    past-due licence running.

    ``urllib`` raises :class:`urllib.error.HTTPError` for *every* non-2xx
    answer - including the 404 that simply means "the seller has not published
    a ledger yet".  Letting that exception escape used to report a *nonexistent
    ledger* as an internet outage, so a revocation could never be enforced.

    Two routes are tried, in this order:

    1. the **GitHub contents API** (:func:`api_url`), answered by the origin -
       a key published a second ago is in that answer;
    2. the URL as it stands, through :func:`bust_cache` - the fallback for a
       non-GitHub mirror, a rate-limited API, or a branch name the translation
       cannot parse.  GitHub's raw CDN ignores the query string, so this copy
       can be up to five minutes old; it is only used when (1) refuses.

    The first ``200`` wins.  When neither route answers 200 the last answered
    status is returned (so a genuine 404 still means "nothing published"), and
    when neither route answers *at all* the network exception is raised.
    """
    import urllib.error
    import urllib.request

    try:  # the API route is optional: a mirror or a local file has no twin
        api = api_url(url)
    except Exception:  # pragma: no cover - pure string handling, but be safe
        api = None

    targets = []
    if api:
        targets.append(
            (
                api,
                {
                    "User-Agent": "OrderCart-licence/1",
                    "Accept": API_RAW_ACCEPT,
                    "X-GitHub-Api-Version": API_VERSION,
                    "Cache-Control": "no-cache",
                },
            )
        )
    targets.append(
        (
            bust_cache(url),
            {
                "User-Agent": "OrderCart-licence/1",
                "Accept": "application/json",
                "Cache-Control": "no-cache",
            },
        )
    )

    answer: Tuple[int, bytes] = (0, b"")
    last_error: Optional[BaseException] = None
    for target, headers in targets:
        request = urllib.request.Request(target, headers=dict(headers))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = int(getattr(response, "status", 200) or 200)
                body = response.read(_MAX_BYTES)
        except urllib.error.HTTPError as exc:
            # The server replied - that is an answer, not an outage.
            try:
                answer = (int(getattr(exc, "code", 0) or 0), exc.read(_MAX_BYTES))
            except Exception:
                answer = (int(getattr(exc, "code", 0) or 0), b"")
            continue
        except Exception as exc:  # DNS, TLS, timeout - try the next route
            last_error = exc
            continue
        if status == 200:
            return status, body
        answer = (status, body)

    if answer[0]:
        return answer
    if last_error is not None:
        raise last_error
    return answer


def fetch_document(
    url: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT,
    fetch: Optional[Fetcher] = None,
) -> Dict[str, Any]:
    """Download the ledger and parse it as JSON (never raises).

    Returns ``{"ok": True, "document": {...}, "url": ...}`` or
    ``{"ok": False, "error": "...", "offline": bool, "url": ...}``.
    ``offline`` tells the caller a network problem happened (as opposed to a
    404 / malformed file).
    """
    target = url or ledger_url()
    getter = fetch or _default_fetch
    try:
        status, body = getter(target, timeout)
    except Exception as exc:  # network, DNS, TLS, timeout ...
        return {
            "ok": False,
            "offline": True,
            "url": target,
            "error": f"cannot reach the licence server ({exc.__class__.__name__})",
        }

    if status == 404:
        return {
            "ok": False,
            "offline": False,
            "url": target,
            "error": "no licence list has been published yet",
        }
    if status != 200:
        return {
            "ok": False,
            "offline": False,
            "url": target,
            "error": f"licence server answered HTTP {status}",
        }
    try:
        document = json.loads(body.decode("utf-8-sig"))
    except Exception:
        return {
            "ok": False,
            "offline": False,
            "url": target,
            "error": "the published licence list is not valid JSON",
        }
    return {"ok": True, "url": target, "document": document}
