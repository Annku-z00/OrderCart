"""
tests/test_neonize_chat_refresh.py
==================================

The neonize client must resolve an internal id whose chat/contact was saved on
the phone **after** the connect-time address-book sync.  These tests pin the
three refresh paths without opening a real WhatsApp connection:

* ``prepare_chat_lookup`` pulls the live address book *before* building the
  per-run index snapshot;
* ``get_chat_by_name`` does one on-demand refresh + rebuild per run when the
  first lookup misses, then retries;
* ``get_all_chats(force_refresh=True)`` pulls the book before listing.
"""

from __future__ import annotations

from types import SimpleNamespace

from whatsapp import neonize_client as nc


def _install_session(monkeypatch) -> object:
    """Return a fake NeonizeSession and make every client build use it."""

    class FakeSession:
        def __init__(self) -> None:
            self.sync_calls = 0

        def sync_contacts(self) -> int:
            self.sync_calls += 1
            return 3

    session = FakeSession()
    monkeypatch.setattr(nc, "get_session", lambda *a, **k: session)
    return session


def test_prepare_chat_lookup_refreshes_contacts_before_the_snapshot(monkeypatch):
    session = _install_session(monkeypatch)

    class FakeStore:
        def __init__(self) -> None:
            self.built = 0

        def prepare_chat_lookup(self, account):
            self.built += 1
            return SimpleNamespace(chats=[{"jid": "1"}, {"jid": "2"}])

    store = FakeStore()
    client = nc.NeonizeClient({}, session_name="acct", store=store)
    client._ensured = True

    count = client.prepare_chat_lookup()

    assert session.sync_calls == 1, "the address book must be refreshed first"
    assert store.built == 1
    assert count == 2
    # A fresh run clears the one-shot on-demand guard.
    assert client._resynced_this_run is False


def test_miss_resyncs_once_then_retries(monkeypatch):
    session = _install_session(monkeypatch)

    class FakeStore:
        def __init__(self) -> None:
            self.known: set[str] = set()
            self.built = 0

        def prepare_chat_lookup(self, account):
            self.built += 1
            # Rebuilding after a sync "learns" the contact saved on the phone.
            self.known.add("12988")
            return SimpleNamespace(chats=[])

        def find_chat(self, account, name):
            if name in self.known:
                return {"jid": "c1", "name": name}
            return None

    store = FakeStore()
    client = nc.NeonizeClient({}, session_name="acct", store=store)
    client._ensured = True

    # First miss -> one refresh + rebuild -> retry succeeds.
    found = client.get_chat_by_name("12988")
    assert found is not None and found["name"] == "12988"
    assert session.sync_calls == 1
    assert store.built == 1

    # A later miss must NOT resync again in the same run.
    assert client.get_chat_by_name("99999") is None
    assert session.sync_calls == 1
    assert store.built == 1


def test_force_refresh_pulls_contacts_before_listing(monkeypatch):
    session = _install_session(monkeypatch)

    class FakeStore:
        def list_chats(self, account, include_groups=False):
            return [{"jid": "c1", "name": "12988"}]

    client = nc.NeonizeClient({}, session_name="acct", store=FakeStore())
    client._ensured = True

    chats = client.get_all_chats(force_refresh=True)
    assert chats == [{"jid": "c1", "name": "12988"}]
    assert session.sync_calls == 1

    # A plain (unforced) read keeps the existing behaviour: no re-sync.
    client.get_all_chats()
    assert session.sync_calls == 1


def test_slow_contact_sync_is_time_bounded_on_a_miss(monkeypatch):
    """A stalled address book must never freeze a run's chat lookup."""
    import time

    monkeypatch.setattr(nc, "CONTACT_REFRESH_TIMEOUT_SECONDS", 0.2)

    class SlowSession:
        def sync_contacts(self) -> int:
            time.sleep(5.0)  # a socket that never answers
            return 1

    monkeypatch.setattr(nc, "get_session", lambda *a, **k: SlowSession())

    class FakeStore:
        def find_chat(self, *a, **k):
            return None  # always a miss

        def prepare_chat_lookup(self, account):
            return SimpleNamespace(chats=[])

    client = nc.NeonizeClient({}, session_name="acct", store=FakeStore())
    client._ensured = True

    started = time.monotonic()
    assert client.get_chat_by_name("12988") is None
    assert time.monotonic() - started < 2.0, "a slow sync must not stall the miss"
