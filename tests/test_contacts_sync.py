"""The neonize address-book sync state that drives the "contacts syncing" pill.

A fresh link delivers contacts late, so the run must not cache an empty book:
``sync_contacts`` records the live count and the UI surfaces it.
"""

import os

from whatsapp.neonize_client import NeonizeSession
from whatsapp.neonize_store import NeonizeStore

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _FakeContact:
    def __init__(self, jid, full):
        self.JID = type("J", (), {"User": jid, "Server": "s.whatsapp.net", "Device": 0})()
        self.Info = type("I", (), {
            "FullName": full, "FirstName": full, "PushName": full,
        })()


class _FakeContacts:
    def __init__(self, contacts):
        self._contacts = contacts

    def get_all_contacts(self):
        return self._contacts


class _FakeClient:
    def __init__(self, contacts):
        self.contact = _FakeContacts(contacts)
        self.is_logged_in = True


def test_contacts_count_reports_the_synced_address_book(tmp_path):
    st = NeonizeStore(str(tmp_path / "state"))
    try:
        assert st.contacts_count("gg") == 0
        st.upsert_contact("gg", "918740023243@s.whatsapp.net",
                          name="12988", full_name="12988")
        assert st.contacts_count("gg") == 1
        assert st.contacts_count("hello") == 0
    finally:
        st.close()


def test_sync_contacts_records_count_and_flag(tmp_path):
    session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
    try:
        session.client = _FakeClient([
            _FakeContact("918740023243", "12988"),
            _FakeContact("918740023244", "12989"),
        ])
        count = session.sync_contacts()
        assert count == 2
        assert session.contacts_count == 2
        assert session.contacts_syncing is False
        assert session.store.contacts_count("gg") == 2
    finally:
        session.store.close()


def test_an_empty_address_book_keeps_the_syncing_flag(tmp_path):
    session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
    try:
        session.client = _FakeClient([])
        count = session.sync_contacts()
        assert count == 0
        assert session.contacts_count == 0
        assert session.contacts_syncing is True
    finally:
        session.store.close()


def test_the_account_card_surfaces_the_contact_state():
    with open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8") as fh:
        script = fh.read()
    with open(os.path.join(ROOT, "ui", "style.css"), encoding="utf-8") as fh:
        css = fh.read()
    assert "contacts syncing…" in script
    assert "account.contacts_syncing" in script
    assert "account.contacts > 0" in script
    assert ".acc-contacts.is-syncing" in css


def _full_contact(user, server, full="", first="", push=""):
    """A fake contact with an explicit JID server (groups, broadcasts, ...)."""
    contact = type("C", (), {})()
    contact.JID = type("J", (), {"User": user, "Server": server, "Device": 0})()
    contact.Info = type("I", (), {
        "FullName": full, "FirstName": first or full, "PushName": push or full,
    })()
    return contact


def test_sync_contacts_keeps_only_saved_numeric(tmp_path):
    session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
    try:
        session.client = _FakeClient([
            _FakeContact("918740023243", "12988"),                        # saved number -> kept
            _full_contact("12036312345", "g.us", full="My Group"),         # group -> dropped
            _full_contact("1234567890", "broadcast", full="Blast"),        # broadcast -> dropped
            _full_contact("12036399999", "newsletter", full="Channel"),    # channel -> dropped
            _full_contact("66645292789868", "lid", full="Lid Person"),     # LID -> dropped
            _full_contact("918740023245", "s.whatsapp.net", push="Unseen"),  # unsaved -> dropped
            _full_contact("abc123", "s.whatsapp.net", full="Named"),       # non-numeric jid -> dropped
        ])
        count = session.sync_contacts()
        assert count == 1
        assert session.store.contacts_count("gg") == 1
        assert session.store.get_contact("gg", "918740023243@s.whatsapp.net").get("name") == "12988"
        assert session.store.get_contact("gg", "12036312345@g.us") == {}
        assert session.store.get_contact("gg", "1234567890@broadcast") == {}
        assert session.store.get_contact("gg", "12036399999@newsletter") == {}
        assert session.store.get_contact("gg", "66645292789868@lid") == {}
        assert session.store.get_contact("gg", "918740023245@s.whatsapp.net") == {}
    finally:
        session.store.close()


def test_replace_purges_stale_rows(tmp_path):
    st = NeonizeStore(str(tmp_path / "state"))
    try:
        # Earlier runs left groups/unsaved rows in the store.
        st.upsert_contact("gg", "12036312345@g.us", name="My Group")
        st.upsert_contact("gg", "918740023244@s.whatsapp.net", name="12989")
        st.upsert_contact("gg", "918740023245@s.whatsapp.net", push_name="Unseen")
        assert st.contacts_count("gg") == 3

        n = st.replace_contacts("gg", [
            {"jid": "918740023243@s.whatsapp.net", "name": "12988", "full_name": "12988"},
            {"jid": "918740023244@s.whatsapp.net", "name": "12989", "full_name": "12989"},
        ])
        assert n == 2
        assert st.contacts_count("gg") == 2
        assert st.get_contact("gg", "12036312345@g.us") == {}
        assert st.get_contact("gg", "918740023245@s.whatsapp.net") == {}
    finally:
        st.close()


def test_replace_keeps_existing_name_when_new_empty(tmp_path):
    st = NeonizeStore(str(tmp_path / "state"))
    try:
        st.replace_contacts("gg", [
            {"jid": "918740023243@s.whatsapp.net", "name": "12988", "full_name": "12988"},
        ])
        # A later sync delivers the same jid without a name (transient): keep old.
        st.replace_contacts("gg", [{"jid": "918740023243@s.whatsapp.net"}])
        assert st.get_contact("gg", "918740023243@s.whatsapp.net").get("name") == "12988"
    finally:
        st.close()


def test_empty_replace_does_not_wipe_populated_book(tmp_path):
    st = NeonizeStore(str(tmp_path / "state"))
    try:
        st.replace_contacts("gg", [
            {"jid": "918740023243@s.whatsapp.net", "name": "12988", "full_name": "12988"},
        ])
        # Fresh link, address book not delivered yet: empty list is a no-op.
        assert st.replace_contacts("gg", []) == 1
        assert st.contacts_count("gg") == 1
    finally:
        st.close()


def test_pushname_never_creates_unsaved_row(tmp_path):
    st = NeonizeStore(str(tmp_path / "state"))
    try:
        st.replace_contacts("gg", [
            {"jid": "918740023243@s.whatsapp.net", "name": "12988", "full_name": "12988"},
        ])
        st._set_contact_pushname("gg", "918740023243@s.whatsapp.net", "Meesho")
        st._set_contact_pushname("gg", "918740023245@s.whatsapp.net", "Stranger")
        # Only the saved row exists, and it gained the pushname.
        assert st.contacts_count("gg") == 1
        assert st.get_contact("gg", "918740023245@s.whatsapp.net") == {}
        assert st.get_contact("gg", "918740023243@s.whatsapp.net").get("push_name") == "Meesho"
    finally:
        st.close()
