"""
tests/test_empty_contacts_fallback.py
=====================================

An **empty** global address book must never make a whole run ``MISSING``.

On 2026-11-16 the ``hello`` account answered
``GET /api/contacts/all?session=hello`` with HTTP 200 and ``[]`` while the
freshly selected session was still loading its contacts.  The client cached
that empty list as authoritative, the lookup skipped the per-chat
``/contacts/{id}`` pass (which *did* carry ``name: "1925"``), and all 26 chats
of the run came back ``MISSING`` — even though WAHA listed them.

Pinned here:

* an empty global list is only trusted for ``_EMPTY_CONTACTS_TTL`` seconds and
  is then fetched again;
* a non-empty list is cached for the client's lifetime (no extra HTTP calls);
* a failed request is never cached at all;
* an empty (or unavailable) global list falls through to the per-chat contact
  pass, which resolves the saved name;
* a non-empty global list stays authoritative — the per-chat pass is not
  walked for every chat (thousands of HTTP calls on WAHA CORE).
"""
from __future__ import annotations

import threading

import pytest

from whatsapp.api_client import WhatsAppAPIClient


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, payload=None, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeSession:
    """Answers ``/api/contacts/all``; records every call."""

    def __init__(self, responses) -> None:
        self._responses = list(responses)
        self.calls = 0

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls += 1
        if not self._responses:
            return _FakeResponse({"contacts": []})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _client() -> WhatsAppAPIClient:
    client = WhatsAppAPIClient(
        base_url="http://localhost:3001",
        api_key="test",
        provider="waha",
        session_name="hello",
    )
    # The real requests.Session is replaced per test.
    client.session = _FakeSession([])
    return client


# ---------------------------------------------------------------------------
# Caching rules
# ---------------------------------------------------------------------------
class TestContactsCache:
    def test_empty_answer_is_retried_after_ttl(self):
        client = _client()
        client.session = _FakeSession(
            [
                _FakeResponse({"contacts": []}),
                _FakeResponse({"contacts": [{"name": "1925"}]}),
            ]
        )

        assert client.get_all_contacts() == []
        assert client.session.calls == 1

        # Within the TTL the empty answer is reused, no second HTTP call.
        assert client.get_all_contacts() == []
        assert client.session.calls == 1

        # Once the TTL has passed the address book is asked again.
        client._all_contacts_cache_time -= client._EMPTY_CONTACTS_TTL + 1.0
        assert client.get_all_contacts() == [{"name": "1925"}]
        assert client.session.calls == 2

        # A non-empty list is settled: no more calls even long after the TTL.
        client._all_contacts_cache_time -= 10_000.0
        assert client.get_all_contacts() == [{"name": "1925"}]
        assert client.session.calls == 2

    def test_failed_request_is_not_cached(self):
        client = _client()
        client.session = _FakeSession(
            [
                _FakeResponse({"contacts": []}, status_code=500),
                _FakeResponse({"contacts": [{"name": "1926"}]}),
            ]
        )

        assert client.get_all_contacts() == []
        assert client._all_contacts_cache is None
        assert client.get_all_contacts() == [{"name": "1926"}]
        assert client.session.calls == 2

    def test_empty_list_is_normalised_from_a_dict(self):
        client = _client()
        client.session = _FakeSession([_FakeResponse({"contacts": []})])
        assert client.get_all_contacts() == []
        assert client._all_contacts_cache == []

    def test_concurrent_chat_workers_fetch_the_address_book_once(self):
        """Four chat workers share one client; the lock collapses the fetch."""
        client = _client()
        client.session = _FakeSession(
            [_FakeResponse({"contacts": [{"name": "1925"}]})]
        )
        results = []

        def _worker():
            results.append(client.get_all_contacts())

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        assert results == [[{"name": "1925"}]] * 4
        assert client.session.calls == 1


# ---------------------------------------------------------------------------
# Lookup fallback
# ---------------------------------------------------------------------------
class TestLookupFallback:
    def test_empty_global_list_falls_back_to_per_chat_contacts(self):
        client = _client()
        client.session = _FakeSession([_FakeResponse({"contacts": []})])
        chat = {"id": "919956061838@s.whatsapp.net", "name": None}

        client._search_chats = lambda name: []          # pass 1: no hits
        client.get_all_chats = lambda force_refresh=False: [chat]
        looked_up = []

        def _contact(chat_id):
            looked_up.append(chat_id)
            return {"name": "1925", "phoneNumber": chat_id}

        client.get_contact_by_id = _contact

        resolved = client.get_chat_by_name("1925")

        assert resolved is chat
        assert looked_up == ["919956061838@s.whatsapp.net"]
        # The global list was asked exactly once for this lookup.
        assert client.session.calls == 1

    def test_non_empty_global_list_stays_authoritative(self):
        client = _client()
        client.session = _FakeSession(
            [_FakeResponse({"contacts": [{"name": "9999", "phoneNumber": "919999999999"}]})]
        )
        chat = {"id": "919956061838@s.whatsapp.net", "name": None}

        client._search_chats = lambda name: []
        client.get_all_chats = lambda force_refresh=False: [chat]

        def _must_not_run(chat_id):  # pragma: no cover - asserted below
            raise AssertionError("per-chat contacts pass must be skipped")

        client.get_contact_by_id = _must_not_run

        assert client.get_chat_by_name("1925") is None
        assert client._all_contacts_cache  # the real list was cached

    def test_empty_global_list_is_retried_by_force_refresh(self):
        client = _client()
        client.session = _FakeSession(
            [
                _FakeResponse({"contacts": []}),
                _FakeResponse({"contacts": [{"name": "1927"}]}),
            ]
        )

        assert client.get_all_contacts() == []
        assert client.get_all_contacts(force_refresh=True) == [{"name": "1927"}]
        assert client.session.calls == 2

    def test_per_chat_misses_do_not_crash_the_lookup(self):
        client = _client()
        client.session = _FakeSession([_FakeResponse({"contacts": []})])
        chat = {"id": "919956061838@s.whatsapp.net", "name": None}

        client._search_chats = lambda name: []
        client.get_all_chats = lambda force_refresh=False: [chat]
        looked_up = []

        def _miss(chat_id):
            looked_up.append(chat_id)
            return None

        client.get_contact_by_id = _miss

        assert client.get_chat_by_name("1925") is None
        assert looked_up == ["919956061838@s.whatsapp.net"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
