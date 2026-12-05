"""
tests/test_ledger_freshness.py
==============================

Why a freshly issued key used to be refused as "not in the seller's list".

The seller's ledger lives in the repository and the app used to read it from
``raw.githubusercontent.com``.  That host sits behind Fastly and answers every
ledger with ``Cache-Control: max-age=300``, and it does **not** treat the query
string as part of its cache key: a brand-new ``?v=<uuid>`` still comes back
``X-Cache: HIT`` with the same ``Source-Age`` as the plain URL (measured on the
live ledger, 2026-11-10).  For up to five minutes the request was therefore
served the **previous** copy - including the copy from before the key existed.
Issuing a key looked like issuing a broken key: ``OC-4B8W-8TBE-YEVP`` was in
``keymaker/licenses.json`` *and* in the pushed commit, yet the activation screen
refused it (``logs/ordercart.log``, 2026-11-10 11:17: ``activation refused
code=not_listed``) because the download it compared against predated the
publish.  A **revocation** had the same five-minute hole, which is worse.

What is pinned here
-------------------
* :func:`licence.remote.api_url` maps the raw ledger URL onto the GitHub
  contents API, which is answered by the origin rather than a shared edge
  cache - that is the route the real fetch uses first, so the *first* check
  after a publish already sees the key;
* the raw URL survives as the fallback (mirror, exhausted API quota, a branch
  name the mapping cannot parse), and :func:`licence.remote.bust_cache` still
  gives that fallback a unique query string, which is what a self-hosted
  mirror needs;
* a 404 on both routes is still "nothing published" (not an outage) and a dead
  network on both is still ``offline`` - the offline-grace window depends on
  that distinction;
* the ``not_listed`` refusal names the ledger that refused it - its publish
  time and how many keys it holds - so "the publish never reached GitHub" can
  be told apart from "wrong key".

No network: ``urllib.request.urlopen`` is replaced by a recorder.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest

from keymaker import crypto as seller_crypto
from keymaker.store import ClientStore
from licence import remote
from licence.verifier import LicenceVerifier

#: The moment the seller published the list in the reported failure.
NOW = datetime(2026, 11, 10, 11, 17, 32)
TODAY = date(2026, 11, 10)
DEVICE = "d_0123456789abcdef"
LEDGER_URL = (
    "https://raw.githubusercontent.com/Annku-z00/OrderCart/main/"
    "keymaker/licenses.json"
)


class _Answer:
    """The sliver of an ``HTTPResponse`` that ``_default_fetch`` reads."""

    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status = status
        self._body = body

    def read(self, size: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> "_Answer":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


# ---------------------------------------------------------------------------
# The cache key
# ---------------------------------------------------------------------------


def test_bust_cache_pins_the_stamp_when_one_is_given():
    """A pinned stamp keeps the expected URL readable in a test."""
    assert remote.bust_cache(
        "https://example.invalid/licenses.json", stamp=1.5
    ) == "https://example.invalid/licenses.json?v=1500000000"


def test_bust_cache_never_repeats_between_two_calls():
    """Two checks in a row must not be answered from the same CDN entry."""
    first = remote.bust_cache(LEDGER_URL)
    second = remote.bust_cache(LEDGER_URL)
    assert first.startswith(LEDGER_URL + "?v=")
    assert second.startswith(LEDGER_URL + "?v=")
    assert first != second


def test_bust_cache_keeps_a_query_string_the_url_already_has():
    assert remote.bust_cache(
        "https://example.invalid/l.json?ref=abc", stamp=2.0
    ) == "https://example.invalid/l.json?ref=abc&v=2000000000"


def test_api_url_maps_the_raw_ledger_to_the_contents_api():
    """The route that is not answered from a shared edge cache."""
    assert remote.api_url(LEDGER_URL) == (
        "https://api.github.com/repos/Annku-z00/OrderCart/contents/"
        "keymaker/licenses.json?ref=main"
    )


def test_api_url_has_no_twin_for_a_host_it_cannot_translate():
    """A mirror, a local file or a short URL is fetched as it stands."""
    assert remote.api_url("https://mirror.example.invalid/licenses.json") is None
    assert remote.api_url("") is None
    assert remote.api_url("https://raw.githubusercontent.com/too/short") is None


def test_api_url_drops_a_query_string_the_raw_url_carries():
    """A ``?v=`` in the configured URL must not leak into ``?ref=``."""
    assert remote.api_url(LEDGER_URL + "?v=123") == remote.api_url(LEDGER_URL)


def test_the_real_fetch_asks_the_api_first(monkeypatch):
    """One request, to the API - no second round trip when it answers."""
    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append(request.full_url)
        return _Answer(b'{"payload": {}}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    assert remote._default_fetch(LEDGER_URL, 5)[0] == 200
    assert seen == [remote.api_url(LEDGER_URL)]


def test_the_real_fetch_falls_back_to_the_raw_url(monkeypatch):
    """A rate-limited API (403) still gets a ledger, from the raw host."""
    import urllib.error

    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append(request.full_url)
        if "api.github.com" in request.full_url:
            raise urllib.error.HTTPError(
                request.full_url, 403, "API rate limit exceeded", None, None
            )
        return _Answer(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    assert remote._default_fetch(LEDGER_URL, 5)[0] == 200
    assert seen[0] == remote.api_url(LEDGER_URL)
    assert seen[1].startswith(LEDGER_URL + "?v=")


def test_the_real_fetch_still_busts_a_url_it_cannot_translate(monkeypatch):
    """On a mirror the query string is still the only lever, so keep it unique."""
    seen = []
    mirror = "https://mirror.example.invalid/licenses.json"

    def fake_urlopen(request, timeout=None):
        seen.append(request.full_url)
        return _Answer(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    assert remote._default_fetch(mirror, 5)[0] == 200
    assert remote._default_fetch(mirror, 5)[0] == 200

    assert len(seen) == 2
    assert all(url.startswith(mirror + "?v=") for url in seen)
    assert seen[0] != seen[1]


def test_a_404_on_both_routes_is_still_nothing_published(monkeypatch):
    """A server that answers 404 is an answer, not an internet outage."""
    import urllib.error

    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", None, None)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    document = remote.fetch_document(LEDGER_URL)

    assert document["ok"] is False
    assert document["offline"] is False
    assert "published" in document["error"]


def test_a_dead_network_on_both_routes_is_reported_as_offline(monkeypatch):
    """The offline grace window needs to know the difference."""
    import urllib.error

    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    document = remote.fetch_document(LEDGER_URL)

    assert document["ok"] is False
    assert document["offline"] is True


def test_one_check_sees_the_key_the_seller_just_published(monkeypatch):
    """The edge cache serves the pre-publish copy; the API route does not.

    Publish -> activate.  The fake raw host behaves exactly like Fastly: it
    ignores the query string and keeps handing out the ledger from *before* the
    key existed, for the whole ``max-age`` window.  Fetching that URL is what
    produced ``not_listed`` for a key that was already published; the API route
    is answered by the origin, so the very first check sees the key.
    """
    stale = {
        "payload": {
            "kind": "ordercart/licence-ledger",
            "generated_at": "2026-11-09T23:48:30",
            "entries": [],
        },
        "signature": "",
    }
    fresh = {
        "payload": {
            "kind": "ordercart/licence-ledger",
            "generated_at": NOW.isoformat(),
            "entries": [{"key_hash": "a" * 64, "name": "jeet 123"}],
        },
        "signature": "",
    }

    def fake_urlopen(request, timeout=None):
        if "api.github.com" in request.full_url:
            return _Answer(json.dumps(fresh).encode("utf-8"))
        return _Answer(json.dumps(stale).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    first = remote.fetch_document(LEDGER_URL)

    assert first["ok"] is True
    assert first["document"] == fresh


# ---------------------------------------------------------------------------
# The refusal message
# ---------------------------------------------------------------------------


@pytest.fixture()
def seller(tmp_path: Path) -> ClientStore:
    """A KeyMaker store with a throwaway keypair (the seller's side)."""
    return ClientStore(tmp_path / "keymaker", clock=lambda: NOW, create_keypair=True)


def public_key_text(store: ClientStore) -> str:
    """The public key as the app embeds it (base64 text, not bytes)."""
    text = store.public_key_path.read_text(encoding="ascii")
    return [line.strip() for line in text.splitlines() if line.strip()][-1]


def ledger_bytes(store: ClientStore) -> bytes:
    """Sign the current client list exactly like ``keymaker publish`` does."""
    payload = seller_crypto.ledger_payload(
        store.ledger_entries(), generated_at=NOW.isoformat()
    )
    return json.dumps(seller_crypto.sign_ledger(store.private_key, payload)).encode(
        "utf-8"
    )


def test_a_refusal_names_the_list_that_refused_it(seller, tmp_path):
    """\"not in the list\" becomes actionable: when the list was made, how big."""
    client, key = seller.add_client("Priya Sharma", plan="monthly")
    seller.delete(client.id)  # the published list no longer carries this key
    seller.add_client("Somebody Else", plan="monthly")  # ... but it is not empty

    verifier = LicenceVerifier(
        str(tmp_path / "state"),
        public_key_text(seller),
        LEDGER_URL,
        fetch=lambda url, timeout: (200, ledger_bytes(seller)),
        clock=lambda: TODAY,
        device=lambda: DEVICE,
    )
    result = verifier.activate(key)

    assert result["ok"] is False
    assert result["code"] == "not_listed"
    assert "not in the seller's list" in result["reason"]
    assert "generated 2026-11-10 11:17" in result["reason"]
    assert "1 key" in result["reason"]
    assert "Check again" in result["reason"]


def test_a_refusal_at_start_names_the_list_too(seller, tmp_path):
    """The already-activated path explains itself the same way on a later start."""
    client, key = seller.add_client("Priya Sharma", plan="monthly")
    state = tmp_path / "state"
    fresh = ledger_bytes(seller)

    activated = LicenceVerifier(
        str(state),
        public_key_text(seller),
        LEDGER_URL,
        fetch=lambda url, timeout, body=fresh: (200, body),
        clock=lambda: TODAY,
        device=lambda: DEVICE,
    )
    assert activated.activate(key)["ok"] is True

    seller.delete(client.id)  # the seller reissued this key
    seller.add_client("Somebody Else", plan="monthly")
    gone = ledger_bytes(seller)

    later = LicenceVerifier(
        str(state),
        public_key_text(seller),
        LEDGER_URL,
        fetch=lambda url, timeout, body=gone: (200, body),
        clock=lambda: TODAY,
        device=lambda: DEVICE,
    )
    status = later.status()

    assert status["trusted"] is False
    assert status["code"] == "not_listed"
    assert "generated 2026-11-10 11:17" in status["reason"]
    assert "1 key" in status["reason"]



def test_bust_cache_leaves_an_empty_url_alone():
    assert remote.bust_cache("") == ""
