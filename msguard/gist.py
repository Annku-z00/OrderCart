"""
msguard/gist.py
===============

The **secret Gist** that holds the published licence ledger.

The seller's online licence database is one GitHub Gist::

    https://api.github.com/gists/a80ca055e78d08bac743be575472aa5b

and the ledger document sits inside it as ``gistfile1.txt`` (older publishes
used ``licenses.json`` and both are read).  KeyMaker ``PATCH``es that file when
the seller presses *Git Push / Publish*; the customer app only ever ``GET``s it.

Why a Gist and not a repository file
------------------------------------
A repository needs a path, a branch and a commit; a Gist is one object with one
``PATCH`` endpoint, so the seller's tool can publish without a git binary and
without knowing a branch name.  Publishing is also instantaneous: the Gist API
is answered by the origin and it answers the freshly written bytes at once, so a
revocation reaches the customer on the very next check (the same trap
``licence/remote.py`` documents for ``raw.githubusercontent.com``, which serves
a five-minute edge cache).

Zero token on the client
------------------------
A *secret* Gist is unlisted, not private: reading it needs the id and nothing
else, which is why no credential ships in the customer build.  The ``?t=<ms>``
cache-buster and ``Cache-Control: no-cache`` are still sent - a proxy that
ignored them could otherwise serve yesterday's list and keep a revoked key
alive.

The ``Date`` response header is returned with the text on purpose: it is the
one clock the customer cannot move, so :mod:`client_guard.verifier` can refuse a
licence the network itself says has expired.

Nothing here imports ``urllib`` at module level (the customer app's start-up
must stay free of network machinery) and every failure is a small dict with
``ok: False`` - never an exception.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, Optional, Tuple

#: The seller's secret Gist - the online licence database.
DEFAULT_GIST_ID = "a80ca055e78d08bac743be575472aa5b"

#: The file inside the Gist that carries the signed ledger document.
GIST_FILE = "gistfile1.txt"

#: Files an older / renamed Gist may carry instead, in the order tried.
GIST_FALLBACK_FILES: Tuple[str, ...] = ("gistfile1.txt", "licenses.json")

#: One Gist object: ``GET`` reads it, ``PATCH`` writes it.
GIST_API = "https://api.github.com/gists/{gist_id}"

#: Identifies the customer app in GitHub's access log.
USER_AGENT = "OrderCartClient"

#: A licence check must never hang the activation screen.
DEFAULT_TIMEOUT = 15.0

#: ``(method, url, headers, body, timeout) -> (status, headers, bytes)``.
Requester = Callable[..., Tuple[int, Any, bytes]]


def gist_api_url(gist_id: str = DEFAULT_GIST_ID, stamp: Optional[float] = None) -> str:
    """The API URL for one Gist, with a cache-busting ``?t=`` value."""
    ident = str(gist_id or DEFAULT_GIST_ID).strip()
    moment = time.time() if stamp is None else stamp
    return f"{GIST_API.format(gist_id=ident)}?t={int(moment * 1000)}"


def write_gist(
    text: str,
    gist_id: str = DEFAULT_GIST_ID,
    file_name: str = GIST_FILE,
    timeout: float = DEFAULT_TIMEOUT,
    token: str = "",
    request: Optional[Requester] = None,
) -> Dict[str, Any]:
    """PATCH the published ledger into the seller's secret Gist (never raises).

    The seller-side write half: KeyMaker used to publish through the GitHub
    *repository* API while every shipped customer only ever reads this Gist, so
    a publish made with the Python KeyMaker never reached a single customer.
    This writes the ledger text into ``file_name`` of the Gist with one PATCH.

    A secret Gist still needs an owner credential to write: ``token`` is the
    seller's PAT (from ``MSG_GITHUB_TOKEN`` or the KeyMaker's config).  It is
    used here only and never stored in the ledger or shipped.

    Returns ``{"ok": True, "gist_id", "file"}`` or ``{"ok": False, "error"}``.
    """
    ident = str(gist_id or DEFAULT_GIST_ID).strip()
    if not ident:
        return {"ok": False, "error": "no Gist id configured"}
    body = str(text or "")
    if not body.strip():
        return {"ok": False, "error": "refusing to publish an empty ledger"}
    headers = {
        "User-Agent": "OrderCartKeyMaker",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = json.dumps(
        {"files": {file_name: {"content": body}}}, ensure_ascii=False
    ).encode("utf-8")
    caller = request or _default_request
    try:
        status, _reply_headers, reply = caller(
            "PATCH", GIST_API.format(gist_id=ident), headers, payload, timeout
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"cannot reach the licence Gist ({exc.__class__.__name__})",
        }
    status = int(status or 0)
    if status not in (200, 201):
        detail = ""
        try:
            detail = json.loads((reply or b"").decode("utf-8", "replace")).get(
                "message", ""
            )
        except Exception:
            detail = (reply or b"")[:200].decode("utf-8", "replace")
        return {"ok": False, "error": f"the Gist answered HTTP {status}: {detail}"}
    return {"ok": True, "gist_id": ident, "file": file_name}



def _default_request(
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> Tuple[int, Any, bytes]:
    """One HTTPS call: ``(status, response headers, body)``; raises on transport."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return (
                int(getattr(response, "status", 200) or 200),
                getattr(response, "headers", {}),
                response.read(),
            )
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:
            payload = b""
        return (
            int(getattr(exc, "code", 0) or 0),
            getattr(exc, "headers", {}),
            payload,
        )


def _header(headers: Any, name: str) -> str:
    """Case-insensitive read of one response header (``""`` when absent)."""
    if not headers:
        return ""
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value:
        return str(value).strip()
    try:
        for key, item in dict(headers).items():
            if str(key).lower() == name.lower() and item:
                return str(item).strip()
    except Exception:
        pass
    return ""


def extract_text(document: Any, file_name: str = GIST_FILE) -> str:
    """The ledger text inside a Gist document (``""`` when it carries none).

    ``files["gistfile1.txt"].content`` is the shipped layout; ``licenses.json``
    is what an older publish left behind, and any single remaining file is the
    last resort - a Gist the seller renamed by hand still has to work.
    """
    if not isinstance(document, dict):
        return ""
    files = document.get("files")
    if not isinstance(files, dict):
        return ""
    order = [file_name] + [name for name in GIST_FALLBACK_FILES if name != file_name]
    order += [name for name in files if name not in order]
    for name in order:
        entry = files.get(name)
        if not isinstance(entry, dict):
            continue
        content = entry.get("content")
        if isinstance(content, str) and content.strip():
            return content
    return ""



def read_gist(
    gist_id: str = DEFAULT_GIST_ID,
    file_name: str = GIST_FILE,
    timeout: float = DEFAULT_TIMEOUT,
    request: Optional[Requester] = None,
) -> Dict[str, Any]:
    """Download the published ledger from the Gist (never raises).

    Returns ``{"ok": True, "text", "date", "source": "gist", ...}`` or
    ``{"ok": False, "offline": bool, "error": ...}``.  ``date`` is the HTTP
    ``Date`` header - the network clock the verifier uses for the expiry check.
    ``offline`` says the network failed, as opposed to a 404 / malformed file
    (the seller has not published yet, which is *not* an outage).
    """
    ident = str(gist_id or DEFAULT_GIST_ID).strip()
    target = gist_api_url(ident)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    caller = request or _default_request
    try:
        status, reply_headers, body = caller("GET", target, headers, None, timeout)
        status = int(status or 0)
        body = body or b""
    except Exception as exc:  # DNS, TLS, timeout ...
        return {
            "ok": False,
            "offline": True,
            "gist_id": ident,
            "error": f"cannot reach the licence Gist ({exc.__class__.__name__})",
        }

    date_header = _header(reply_headers, "Date")
    if status == 404:
        return {
            "ok": False,
            "offline": False,
            "gist_id": ident,
            "date": date_header,
            "error": "the seller's licence Gist was not found",
        }
    if status != 200:
        return {
            "ok": False,
            "offline": False,
            "gist_id": ident,
            "date": date_header,
            "error": f"the licence Gist answered HTTP {status}",
        }
    try:
        document = json.loads(body.decode("utf-8-sig"))
    except Exception:
        return {
            "ok": False,
            "offline": False,
            "gist_id": ident,
            "date": date_header,
            "error": "the licence Gist is not valid JSON",
        }
    if isinstance(document, dict) and document.get("truncated"):
        return {
            "ok": False,
            "offline": False,
            "gist_id": ident,
            "date": date_header,
            "error": "the licence Gist is too large to read in one answer",
        }
    text = extract_text(document, file_name)
    if not text:
        return {
            "ok": False,
            "offline": False,
            "gist_id": ident,
            "date": date_header,
            "error": f"the licence Gist carries no {file_name}",
        }
    updated = str((document or {}).get("updated_at") or "")
    return {
        "ok": True,
        "text": text,
        "date": date_header,
        "source": "gist",
        "gist_id": ident,
        "sha": updated,
        "updated_at": updated,
    }
