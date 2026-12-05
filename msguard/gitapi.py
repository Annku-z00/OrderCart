"""
msguard/gitapi.py
=================

The Git side of the licence system, over plain HTTPS - no ``git`` binary.

The seller never runs a build step to publish: KeyMaker signs ``licenses.json``
locally and commits it with the **GitHub contents API**::

    GET  /repos/<owner>/<repo>/contents/<path>?ref=<branch>   -> sha + text
    PUT  /repos/<owner>/<repo>/contents/<path>                -> commit

and the customer app reads the same file back with no token at all.

Why the contents API and not ``raw.githubusercontent.com``
----------------------------------------------------------
``raw.`` is served by a shared edge cache with ``max-age=300`` and it ignores
the query string when it builds its cache key, so a **revocation published a
second ago** could be served as the copy from before it existed (the same trap
``licence/remote.py`` documents for the other product).  The contents API is
answered by the origin, so it sees the new commit at once.  The raw URL is kept
as the fallback for a quota-limited / non-GitHub mirror, and only there does
cache busting help at all.

Everything here is a small ``dict`` with ``ok`` and a readable ``error`` - no
exception escapes into the UI.  ``urllib`` is imported lazily so the customer
app's start-up stays free of network machinery.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Dict, Optional, Tuple

#: The repository the ledger normally lives in.
DEFAULT_REPO = "Annku-z00/MeeshoGuard"
DEFAULT_BRANCH = "main"
DEFAULT_LEDGER_PATH = "licenses.json"

API_BASE = "https://api.github.com"
RAW_BASE = "https://raw.githubusercontent.com"

#: A commit needs a message; this one shows up in the seller's GitHub history.
DEFAULT_COMMIT_MESSAGE = "licence: publish signed ledger"

#: Requests are always bounded - a UI action must never hang on the network.
DEFAULT_TIMEOUT = 15.0

#: ``(method, url, headers, body, timeout) -> (status, bytes)``.
Requester = Any


class GitError(ValueError):
    """Raised for a repository reference that cannot be parsed."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def parse_repo(value: str) -> Tuple[str, str]:
    """``"owner/name"``, ``"https://github.com/owner/name"`` or a clone URL."""
    text = str(value or "").strip()
    if not text:
        raise GitError("no repository is configured")
    for prefix in ("https://github.com/", "http://github.com/", "git@github.com:"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    text = text.strip().strip("/")
    if text.endswith(".git"):
        text = text[: -len(".git")]
    parts = [part for part in text.split("/") if part]
    if len(parts) != 2:
        raise GitError(f"{value!r} is not an 'owner/repository' pair")
    return parts[0], parts[1]


def contents_url(repo: str, path: str, branch: str = "") -> str:
    owner, name = parse_repo(repo)
    url = f"{API_BASE}/repos/{owner}/{name}/contents/{str(path).lstrip('/')}"
    if branch:
        url += f"?ref={branch}"
    return url


def raw_url(repo: str, path: str, branch: str = DEFAULT_BRANCH) -> str:
    owner, name = parse_repo(repo)
    return (
        f"{RAW_BASE}/{owner}/{name}/{branch}/{str(path).lstrip('/')}"
    )


def bust_cache(url: str) -> str:
    """Add a unique query value (only useful on hosts that honour it)."""
    joiner = "&" if "?" in url else "?"
    return f"{url}{joiner}msguard={int(time.time() * 1000)}"


def _default_request(
    method: str, url: str, headers: Dict[str, str], body: Optional[bytes], timeout: float
) -> Tuple[int, bytes]:
    """One HTTPS call; returns ``(status, body)`` and raises on transport error."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(getattr(response, "status", 200) or 200), response.read()
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:
            payload = b""
        return int(getattr(exc, "code", 0) or 0), payload


def _api_headers(token: str = "") -> Dict[str, str]:
    headers = {
        "User-Agent": "msguard/1",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Cache-Control": "no-cache",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _error_text(payload: bytes, status: int) -> str:
    """GitHub's ``{"message": "..."}`` or a bare status."""
    try:
        parsed = json.loads(payload.decode("utf-8", "replace"))
        message = str((parsed or {}).get("message") or "").strip()
    except Exception:
        message = ""
    if message:
        return f"GitHub said: {message} (HTTP {status})"
    return f"GitHub answered HTTP {status}"


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------
def read_file(
    repo: str,
    path: str = DEFAULT_LEDGER_PATH,
    branch: str = DEFAULT_BRANCH,
    *,
    token: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    request: Optional[Requester] = None,
) -> Dict[str, Any]:
    """Read a file from the repository (``{ok, text, sha, status, ...}``).

    Uses the contents API so a publishing admin and a reading customer always
    see the same commit.  A 404 is a real answer ("not published yet"), not an
    outage, and is reported as ``ok: False`` with ``missing: True``.
    """
    caller = request or _default_request
    try:
        url = contents_url(repo, path, branch)
        status, payload = caller("GET", url, _api_headers(token), None, timeout)
    except Exception as exc:
        return {"ok": False, "offline": True, "error": f"cannot reach GitHub ({exc.__class__.__name__})"}
    if status == 404:
        return {"ok": False, "missing": True, "status": 404, "error": "the licence list is not published yet"}
    if status == 403 and b"rate limit" in payload.lower():
        return {"ok": False, "status": 403, "error": "GitHub rate limit reached - try again in a minute"}
    if status != 200:
        return {"ok": False, "status": status, "error": _error_text(payload, status)}
    try:
        envelope = json.loads(payload.decode("utf-8", "replace"))
    except Exception:
        return {"ok": False, "status": status, "error": "GitHub returned unreadable JSON"}
    if not isinstance(envelope, dict):
        return {"ok": False, "status": status, "error": "GitHub returned an unexpected answer"}
    if envelope.get("type") not in (None, "file"):
        return {"ok": False, "status": status, "error": f"{path} is not a file"}
    text = ""
    if isinstance(envelope.get("content"), str) and envelope.get("encoding") == "base64":
        try:
            text = base64.b64decode(envelope["content"]).decode("utf-8-sig")
        except Exception:
            return {"ok": False, "status": status, "error": f"{path} is not valid base64 text"}
    elif isinstance(envelope.get("download_url"), str) and envelope["download_url"]:
        text = _read_raw(envelope["download_url"], timeout, caller)
    return {
        "ok": True,
        "status": status,
        "text": text,
        "sha": str(envelope.get("sha") or ""),
        "size": envelope.get("size"),
    }


def _read_raw(url: str, timeout: float, caller: Requester) -> str:
    """Fetch a ``download_url`` / raw URL as text (``""`` when it fails)."""
    headers = {
        "User-Agent": "msguard/1",
        # GitHub front-ends the raw host with a CDN.  A unique query value is
        # not enough on its own (a re-publish returns the same bytes within the
        # same second), so the cache is told not to serve a stored copy either.
        "Cache-Control": "no-cache, no-store, max-age=0",
        "Pragma": "no-cache",
    }
    try:
        status, payload = caller("GET", bust_cache(url), headers, None, timeout)
    except Exception:
        return ""
    if status != 200:
        return ""
    return payload.decode("utf-8-sig", "replace")


def read_public_text(
    repo: str,
    path: str = DEFAULT_LEDGER_PATH,
    branch: str = DEFAULT_BRANCH,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    request: Optional[Requester] = None,
) -> Dict[str, Any]:
    """Read the ledger with **no token** - the customer's path.

    Tries the contents API first (origin, always fresh) and falls back to the
    raw host (shared cache, possibly a few minutes stale) only when the API
    refuses.  ``source`` says which one answered, and the caller logs it.
    """
    api = read_file(repo, path, branch, timeout=timeout, request=request)
    if api.get("ok"):
        return {**api, "source": "api"}
    raw = raw_url(repo, path, branch)
    caller = request or _default_request
    text = _read_raw(raw, timeout, caller) if raw else ""
    if text.strip():
        return {
            "ok": True,
            "text": text,
            "sha": "",
            "source": "raw",
            "error": "",
            "warning": str(api.get("error") or ""),
        }
    return api


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------
def write_file(
    repo: str,
    path: str,
    text: str,
    *,
    token: str,
    branch: str = DEFAULT_BRANCH,
    message: str = DEFAULT_COMMIT_MESSAGE,
    sha: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    request: Optional[Requester] = None,
) -> Dict[str, Any]:
    """Commit ``text`` to ``path`` through the contents API.

    ``sha`` is required by GitHub when the file already exists and is fetched
    here when the caller does not supply it, so a publish is one call for the
    UI.  A missing token is refused *before* the network, because the error
    GitHub returns for an anonymous write is unhelpfully worded.
    """
    if not str(token or "").strip():
        return {"ok": False, "error": "no GitHub token is set - add one in the Git settings"}
    caller = request or _default_request
    current_sha = sha
    if not current_sha:
        existing = read_file(repo, path, branch, token=token, timeout=timeout, request=request)
        if existing.get("ok"):
            current_sha = str(existing.get("sha") or "")
        elif existing.get("offline"):
            return {"ok": False, "offline": True, "error": str(existing.get("error") or "offline")}
    body: Dict[str, Any] = {
        "message": message or DEFAULT_COMMIT_MESSAGE,
        "content": base64.b64encode(str(text).encode("utf-8")).decode("ascii"),
        "branch": branch or DEFAULT_BRANCH,
    }
    if current_sha:
        body["sha"] = current_sha
    try:
        url = contents_url(repo, path)
        status, payload = caller(
            "PUT",
            url,
            {**_api_headers(token), "Content-Type": "application/json"},
            json.dumps(body).encode("utf-8"),
            timeout,
        )
    except Exception as exc:
        return {"ok": False, "offline": True, "error": f"cannot reach GitHub ({exc.__class__.__name__})"}
    if status in (200, 201):
        answer: Dict[str, Any] = {"ok": True, "status": status}
        try:
            parsed = json.loads(payload.decode("utf-8", "replace"))
            commit = (parsed or {}).get("commit") or {}
            answer["commit"] = str(commit.get("sha") or "")
            answer["url"] = str((commit.get("html_url") or ""))
            answer["sha"] = str(((parsed or {}).get("content") or {}).get("sha") or "")
        except Exception:
            pass
        return answer
    if status == 409:
        return {
            "ok": False,
            "status": 409,
            "error": "the licence list changed on GitHub while publishing - press Publish again",
        }
    return {"ok": False, "status": status, "error": _error_text(payload, status)}


def publish_ledger(
    repo: str,
    text: str,
    *,
    token: str,
    branch: str = DEFAULT_BRANCH,
    path: str = DEFAULT_LEDGER_PATH,
    message: str = DEFAULT_COMMIT_MESSAGE,
    request: Optional[Requester] = None,
) -> Dict[str, Any]:
    """The one call KeyMaker's *Publish* button makes."""
    try:
        parse_repo(repo)
    except GitError as exc:
        return {"ok": False, "error": str(exc)}
    result = write_file(
        repo, path, text, token=token, branch=branch, message=message, request=request
    )
    if result.get("ok"):
        result["raw_url"] = raw_url(repo, path, branch)
        result["page_url"] = f"https://github.com/{parse_repo(repo)[0]}/{parse_repo(repo)[1]}/blob/{branch}/{path}"
    return result
