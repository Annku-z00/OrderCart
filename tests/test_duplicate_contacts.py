"""
tests/test_duplicate_contacts.py
================================

The address book can hold **two contacts under the same saved name** — a
customer who wrote from two numbers, or a duplicated entry.  The seller saves
the internal id as the contact name, so both entries look identical to the app.

Only one of the two has a conversation.  The lookup used to return the *first*
match, which for chats 17101 / 17103 / 17120 was the dead entry: the messages
endpoint answered ``[]`` and the chat came out ``NO-IMAGE`` — while the real
conversation sat under the other number.  Chat 17108 worked only because its
live contact happened to come first in the address book.

Pinned here:

* with two matching contacts, the one whose phone JID is in the chat list wins
  — regardless of the order in the address book;
* a lid-shaped chat id also counts;
* when the chat list cannot tell (no candidate in it — WAHA omits chats
  without a conversation timestamp and lags behind a re-sync), the messages
  endpoint decides: the candidate that actually holds a conversation wins;
* when no candidate holds a conversation, the first match is kept;
* a single match is never probed (no extra request);
* the resolved chat id is the phone JID, which is what the messages endpoint
  accepts.

No network: the contacts, chat lists and liveness probe are injected.
"""

from __future__ import annotations

from whatsapp.api_client import WhatsAppAPIClient

LIVE = "919980381764"
DEAD = "918639853105"


def make_client(contacts, chats, live=None):
    client = WhatsAppAPIClient(
        base_url="http://localhost:3001",
        api_key="test-key",
        session_name="jeetu",
        chat_cache_ttl=0,
    )
    client.get_all_contacts = lambda force_refresh=False: list(contacts)
    client.get_all_chats = lambda force_refresh=False: list(chats)
    client._search_chats = lambda name: []
    live_chats = set(live or ())
    client._chat_has_messages = lambda chat_id: chat_id in live_chats
    return client


def contact(name, phone, lid=None, cid=None):
    record = {"name": name, "id": cid or f"{phone}@c.us", "phoneNumber": f"{phone}@s.whatsapp.net"}
    if lid:
        record["lid"] = lid
    return record


class TestTwoContactsOneName:
    def test_the_live_contact_wins_even_when_it_is_second(self):
        contacts = [
            contact("17103", DEAD, lid="100528625311762@lid"),
            contact("17103", LIVE, lid="269045442076907@lid"),
        ]
        chats = [{"id": f"{LIVE}@s.whatsapp.net"}]

        chat = make_client(contacts, chats).get_chat_by_name("17103")

        assert chat is not None
        assert chat["id"] == f"{LIVE}@s.whatsapp.net"

    def test_the_live_contact_wins_when_it_is_first(self):
        contacts = [
            contact("17108", LIVE),
            contact("17108", DEAD),
        ]
        chats = [{"id": f"{LIVE}@s.whatsapp.net"}]

        chat = make_client(contacts, chats).get_chat_by_name("17108")

        assert chat is not None
        assert chat["id"] == f"{LIVE}@s.whatsapp.net"

    def test_a_lid_shaped_chat_id_also_matches(self):
        contacts = [
            contact("17120", DEAD),
            contact("17120", LIVE, lid="60074194137179@lid"),
        ]
        chats = [{"id": "60074194137179@lid"}]

        chat = make_client(contacts, chats).get_chat_by_name("17120")

        assert chat is not None
        assert chat["id"] == f"{LIVE}@s.whatsapp.net"


class TestFallbacks:
    def test_one_contact_is_returned_as_before(self):
        contacts = [contact("17103", DEAD)]
        chats: list = []

        chat = make_client(contacts, chats).get_chat_by_name("17103")

        assert chat is not None
        assert chat["id"] == f"{DEAD}@s.whatsapp.net"

    def test_a_single_match_is_never_probed(self):
        probed: list = []
        client = make_client([contact("17103", DEAD)], [])
        client._chat_has_messages = lambda chat_id: probed.append(chat_id) or True

        client.get_chat_by_name("17103")

        assert probed == []

    def test_no_candidate_in_the_chat_list_keeps_the_first_match(self):
        contacts = [
            contact("17103", DEAD),
            contact("17103", LIVE),
        ]
        chats = [{"id": "919000000000@s.whatsapp.net"}]

        chat = make_client(contacts, chats).get_chat_by_name("17103")

        assert chat is not None
        assert chat["id"] == f"{DEAD}@s.whatsapp.net"

    def test_a_name_that_matches_nothing_is_still_missing(self):
        contacts = [contact("17103", DEAD)]
        chats = [{"id": f"{DEAD}@s.whatsapp.net"}]

        assert make_client(contacts, chats).get_chat_by_name("99999") is None


class TestChatListCannotDecide:
    """The chat list lagged behind: 17101 / 17103 / 17120 came out NO-IMAGE.

    On 2026-11-04 every id resolved through all-contacts, the live phone was
    missing from the chat list and the first address-book entry was the dead
    duplicate.  The messages endpoint settles it without guessing.
    """

    def test_the_candidate_that_holds_a_conversation_wins(self):
        contacts = [
            contact("17101", DEAD),
            contact("17101", LIVE),
        ]

        chat = make_client(
            contacts, [], live={f"{LIVE}@s.whatsapp.net"}
        ).get_chat_by_name("17101")

        assert chat is not None
        assert chat["id"] == f"{LIVE}@s.whatsapp.net"

    def test_the_live_candidate_wins_even_when_it_is_first(self):
        contacts = [
            contact("17101", LIVE),
            contact("17101", DEAD),
        ]

        chat = make_client(
            contacts, [], live={f"{LIVE}@s.whatsapp.net"}
        ).get_chat_by_name("17101")

        assert chat is not None
        assert chat["id"] == f"{LIVE}@s.whatsapp.net"

    def test_no_candidate_with_a_conversation_keeps_the_first_match(self):
        contacts = [
            contact("17116", DEAD),
            contact("17116", LIVE),
        ]

        chat = make_client(contacts, [], live=set()).get_chat_by_name("17116")

        assert chat is not None
        assert chat["id"] == f"{DEAD}@s.whatsapp.net"

    def test_a_candidate_without_a_usable_chat_id_is_skipped(self):
        contacts = [
            {"name": "17101", "id": None, "phoneNumber": "", "lid": ""},
            contact("17101", LIVE),
        ]

        chat = make_client(
            contacts, [], live={f"{LIVE}@s.whatsapp.net"}
        ).get_chat_by_name("17101")

        assert chat is not None
        assert chat["id"] == f"{LIVE}@s.whatsapp.net"


class TestRepeatTitlesInContacts:
    """A repeat-customer title can survive only in the address book.

    On WAHA CORE the chat list usually carries no saved name (the
    ``@lid`` rows have no ``name`` field), so ``"15363 .15970"`` is
    visible only on the contact record.  The all-contacts pass must
    therefore repeat the chat list's whole-word rule: either id of the
    title resolves, ``1597`` never does, and the saved title survives
    on the returned chat so the orchestrator can flag the repeat.
    """

    def test_either_id_in_a_combined_title_resolves(self):
        contacts = [contact("15363 .15970", LIVE)]

        for target in ("15363", "15970"):
            chat = make_client(contacts, []).get_chat_by_name(target)
            assert chat is not None, target
            assert chat["id"] == f"{LIVE}@s.whatsapp.net"

    def test_the_saved_title_is_kept_on_the_returned_chat(self):
        contacts = [contact("15363 .15970", LIVE)]
        chats = [{"id": f"{LIVE}@s.whatsapp.net"}]

        chat = make_client(contacts, chats).get_chat_by_name("15970")

        assert chat is not None
        # The repeat-customer rule reads chat["name"]; dropping it here
        # would let a mixed chat be OCR'd as if it held one order.
        assert chat["name"] == "15363 .15970"

    def test_a_numeric_prefix_still_does_not_match(self):
        contacts = [contact("15363 .15970", LIVE)]

        assert make_client(contacts, []).get_chat_by_name("1597") is None

    def test_an_exact_name_wins_over_a_relaxed_title(self):
        exact = "919800000001"
        relaxed = "919800000002"
        contacts = [
            contact("15970 .15971", relaxed),
            contact("15970", exact),
        ]

        chat = make_client(contacts, []).get_chat_by_name("15970")

        assert chat is not None
        assert chat["id"] == f"{exact}@s.whatsapp.net"

    def test_a_pushname_is_never_a_relaxed_match(self):
        contacts = [
            {
                "name": "",
                "pushname": "Priya 15970",
                "id": f"{LIVE}@c.us",
                "phoneNumber": f"{LIVE}@s.whatsapp.net",
            }
        ]

        assert make_client(contacts, []).get_chat_by_name("15970") is None
