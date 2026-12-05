"""Lookup performance and parity for the neonize chat store.

The old ``NeonizeStore.find_chat`` re-read the chat/contact tables and ran a
separate ``lid_map`` query for **every** chat on **every** internal id.  On a
5,000-chat account that was ~17 s per id, and the orchestrator's lookup lock
made the four chat workers take turns.  These tests pin the replacement:

* the bulk alias map returns exactly what the old per-row query returned;
* the indexed lookup chooses the same chat as the old algorithm;
* one prepared snapshot + 20 lookups finishes well under half a second;
* a lookup runs a constant number of SQL statements (zero once prepared);
* four threads can resolve ids at the same time without SQLite errors.
"""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.orchestrator import Orchestrator
from whatsapp.neonize_store import NeonizeStore

ACCOUNT = "hy"


# ---------------------------------------------------------------------------
# Legacy reference implementation (the code the index replaced)
# ---------------------------------------------------------------------------
def _legacy_alias_jids(store: NeonizeStore, account: str, jid: str):
    """The old ``_alias_jids_locked``: one SQL query per JID."""
    jid = str(jid or "").strip()
    if not jid:
        return []
    rows = store._session.execute(
        "SELECT lid_jid, pn_jid FROM lid_map "
        "WHERE account=? AND (lid_jid=? OR pn_jid=?)",
        (account, jid, jid),
    ).fetchall()
    result = [jid]
    for row in rows:
        for value in (str(row["lid_jid"] or ""), str(row["pn_jid"] or "")):
            if value and value not in result:
                result.append(value)
    return result


def _legacy_pick_live(store: NeonizeStore, account: str, pool):
    if not pool:
        return None
    if len(pool) == 1:
        return pool[0]

    def _score(chat):
        jid = str(chat.get("jid") or "")
        return (
            store.count_messages(account, jid),
            1 if int(chat.get("last_message_ts") or 0) else 0,
            int(chat.get("last_message_ts") or 0),
        )

    pool.sort(key=_score, reverse=True)
    return pool[0]


def _legacy_find_chat(store: NeonizeStore, account: str, target: str):
    """A verbatim copy of the old ``find_chat`` algorithm."""
    target = str(target or "").strip().lower()
    if not target:
        return None
    account = str(account or "default")

    chats = store.list_chats(account, include_groups=False)
    with store._lock:
        contact_rows = store._all_contacts_locked(account)
    contacts = {str(c.get("jid")): c for c in (dict(r) for r in contact_rows)}

    enriched = []
    for chat in chats:
        names = list(store._chat_names(chat))
        aliases = _legacy_alias_jids(store, account, str(chat.get("jid") or ""))
        contact = None
        for alias in aliases:
            contact = contacts.get(alias)
            if contact is not None:
                break
        if contact:
            names.extend(store._contact_names(contact))
            if not chat.get("contact_jid"):
                chat["contact_jid"] = str(contact.get("jid") or "")
            if not chat.get("contact_name"):
                for key in ("name", "full_name", "first_name"):
                    if contact.get(key):
                        chat["contact_name"] = str(contact[key])
                        break
            if not chat.get("name"):
                chat["name"] = str(
                    contact.get("name") or contact.get("full_name") or ""
                )
            if not chat.get("display_name"):
                chat["display_name"] = str(contact.get("full_name") or "")
        enriched.append((chat, names))

    exact = [
        chat for chat, names in enriched
        if any(n.lower() == target for n in names)
    ]
    pool = exact
    if not pool:
        pattern = re.compile(
            r"(?<!\w)" + re.escape(target) + r"(?!\w)", re.IGNORECASE
        )
        pool = [
            chat for chat, names in enriched
            if any(pattern.search(n) for n in names)
        ]

    chosen = _legacy_pick_live(store, account, pool)
    if chosen is not None:
        return store._chat_dict(chosen)

    contact_matches = [
        contact for contact in contacts.values()
        if any(n.lower() == target for n in store._contact_names(contact))
    ]
    if not contact_matches:
        pattern = re.compile(
            r"(?<!\w)" + re.escape(target) + r"(?!\w)", re.IGNORECASE
        )
        contact_matches = [
            contact for contact in contacts.values()
            if any(pattern.search(n) for n in store._contact_names(contact))
        ]
    if contact_matches:
        def _score(contact):
            jid = str(contact.get("jid") or "")
            aliases = _legacy_alias_jids(store, account, jid)
            has_chat = 1 if any(
                str(c.get("jid") or "") in aliases for c in chats
            ) else 0
            messages = max(
                (store.count_messages(account, a) for a in aliases), default=0
            )
            return (messages, has_chat)

        contact_matches.sort(key=_score, reverse=True)
        contact = contact_matches[0]
        jid = str(contact.get("jid") or "")
        aliases = _legacy_alias_jids(store, account, jid)
        live = _legacy_pick_live(
            store,
            account,
            [c for c in chats if str(c.get("jid") or "") in aliases],
        )
        if live is not None:
            live = dict(live)
            live["name"] = str(
                contact.get("name") or contact.get("full_name")
                or live.get("name") or ""
            )
            live["display_name"] = str(
                contact.get("full_name") or live.get("display_name") or ""
            )
            live["contact_jid"] = jid
            live["contact_name"] = str(
                contact.get("name") or contact.get("full_name") or ""
            )
            return store._chat_dict(live)
        return store._chat_dict({
            "jid": jid,
            "name": str(contact.get("name") or contact.get("full_name") or ""),
            "display_name": str(contact.get("full_name") or ""),
            "push_name": str(contact.get("push_name") or ""),
            "contact_jid": jid,
            "contact_name": str(contact.get("name") or ""),
            "is_group": 0,
            "last_message_ts": 0,
        })
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _seed_semantic_store(store: NeonizeStore) -> None:
    """A store covering every branch of the lookup ladder."""
    # Exact chat name + a message (live).
    store.upsert_chat(ACCOUNT, "9111@s.whatsapp.net", name="4201")
    store.upsert_message(
        ACCOUNT, "9111@s.whatsapp.net", "m1", timestamp=1, text="hi"
    )
    # LID chat resolved through the saved phone contact.
    store.upsert_lid_mapping(ACCOUNT, "111@lid", "9222@s.whatsapp.net")
    store.upsert_contact(
        ACCOUNT, "9222@s.whatsapp.net", full_name="4202"
    )
    store.upsert_chat(ACCOUNT, "111@lid")
    store.upsert_message(ACCOUNT, "111@lid", "m2", timestamp=2, text="hi")
    # Relaxed whole-word match.
    store.upsert_chat(ACCOUNT, "9333@s.whatsapp.net", name="4203 (Meesho)")
    store.upsert_message(
        ACCOUNT, "9333@s.whatsapp.net", "m3", timestamp=3, text="hi"
    )
    # Two chats with the same name: the one with messages wins.
    store.upsert_chat(ACCOUNT, "9444@s.whatsapp.net", name="4204")
    store.upsert_chat(ACCOUNT, "9555@s.whatsapp.net", name="4204")
    store.upsert_message(
        ACCOUNT, "9555@s.whatsapp.net", "m4", timestamp=4, text="hi"
    )
    store.upsert_message(
        ACCOUNT, "9555@s.whatsapp.net", "m5", timestamp=5, text="hi"
    )
    # Contact-only (no chat row).
    store.upsert_contact(
        ACCOUNT, "9666@s.whatsapp.net", full_name="4206"
    )
    # Duplicate contacts: the one holding messages wins.
    store.upsert_contact(
        ACCOUNT, "9777@s.whatsapp.net", full_name="4207"
    )
    store.upsert_contact(
        ACCOUNT, "9888@s.whatsapp.net", full_name="4207"
    )
    store.upsert_message(
        ACCOUNT, "9888@s.whatsapp.net", "m6", timestamp=6, text="hi"
    )
    # A chat that exists but holds no messages (dormant fallback).
    store.upsert_chat(ACCOUNT, "9999@s.whatsapp.net", name="4209")
    # One phone JID with two LIDs.
    store.upsert_lid_mapping(ACCOUNT, "222@lid", "9001@s.whatsapp.net")
    store.upsert_lid_mapping(ACCOUNT, "333@lid", "9001@s.whatsapp.net")
    store.upsert_chat(ACCOUNT, "9001@s.whatsapp.net", name="4210")
    store.upsert_message(
        ACCOUNT, "9001@s.whatsapp.net", "m7", timestamp=7, text="hi"
    )


def _seed_large_store(
    store: NeonizeStore,
    *,
    chats: int = 5100,
    mappings: int = 7600,
    targets: int = 20,
) -> list:
    """Bulk-insert a realistic account without 5,000 individual commits."""
    session = store._session
    messages = store._messages

    chat_rows = []
    target_names = [str(5000 + index) for index in range(targets)]
    for index in range(chats):
        jid = f"{910000000000 + index}@s.whatsapp.net"
        name = target_names[index] if index < targets else ""
        chat_rows.append(
            (ACCOUNT, jid, name, "", "", "", "", 0, index, "")
        )
    session.executemany(
        "INSERT OR REPLACE INTO chats "
        "(account, jid, name, display_name, push_name, contact_jid, "
        " contact_name, is_group, last_message_ts, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        chat_rows,
    )

    lid_rows = []
    for index in range(mappings):
        lid = f"{70000000000000 + index}@lid"
        pn = f"{910000000000 + (index % chats)}@s.whatsapp.net"
        lid_rows.append((ACCOUNT, lid, pn, ""))
    session.executemany(
        "INSERT OR REPLACE INTO lid_map "
        "(account, lid_jid, pn_jid, updated_at) VALUES (?, ?, ?, ?)",
        lid_rows,
    )
    session.commit()

    message_rows = [
        (ACCOUNT, f"{910000000000 + index}@s.whatsapp.net", f"msg-{index}", 1,
         "text", "hi")
        for index in range(targets)
    ]
    messages.executemany(
        "INSERT OR REPLACE INTO messages "
        "(account, chat_jid, message_id, timestamp, msg_type, text) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        message_rows,
    )
    messages.commit()
    return target_names


def _count_queries(store: NeonizeStore):
    """Context-manager-ish helper returning a counter and a reset callable."""
    counter = {"n": 0}

    def _trace(_sql: str) -> None:
        counter["n"] += 1

    store._session.set_trace_callback(_trace)
    store._messages.set_trace_callback(_trace)
    return counter


def _stop_counting(store: NeonizeStore) -> None:
    store._session.set_trace_callback(None)
    store._messages.set_trace_callback(None)


@pytest.fixture()
def store(tmp_path):
    st = NeonizeStore(str(tmp_path))
    yield st
    st.close()


# ---------------------------------------------------------------------------
# 1. Alias parity with the old per-row SQL
# ---------------------------------------------------------------------------
def test_alias_resolution_matches_the_old_per_row_query(store):
    store.upsert_lid_mapping(ACCOUNT, "111@lid", "9111@s.whatsapp.net")
    store.upsert_lid_mapping(ACCOUNT, "222@lid", "9111@s.whatsapp.net")
    store.upsert_lid_mapping(ACCOUNT, "333@lid", "9333@s.whatsapp.net")

    for jid in (
        "111@lid",
        "222@lid",
        "333@lid",
        "9111@s.whatsapp.net",
        "9333@s.whatsapp.net",
        "999@lid",  # no mapping at all
    ):
        assert store._alias_jids(ACCOUNT, jid) == _legacy_alias_jids(
            store, ACCOUNT, jid
        )


def test_alias_map_is_invalidated_when_a_mapping_is_added(store):
    store.upsert_chat(ACCOUNT, "555@lid")
    store.upsert_contact(ACCOUNT, "9555@s.whatsapp.net", full_name="4555")

    # Before the bridge the address book resolves to the phone JID.
    assert store.find_chat(ACCOUNT, "4555")["id"] == "9555@s.whatsapp.net"

    store.upsert_lid_mapping(ACCOUNT, "555@lid", "9555@s.whatsapp.net")

    # The cached alias map must not hide the new bridge.
    assert "555@lid" in store._alias_jids(ACCOUNT, "9555@s.whatsapp.net")
    assert store.find_chat(ACCOUNT, "4555")["id"] == "555@lid"


# ---------------------------------------------------------------------------
# 2. find_chat parity with the old algorithm
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "target",
    [
        "4201",   # exact chat name
        "4202",   # LID chat + saved contact
        "4203",   # relaxed whole-word match
        "420",    # prefix must never match
        "4204",   # duplicate names, live chat wins
        "4206",   # contact-only fallback
        "4207",   # duplicate contacts, the one with messages wins
        "4209",   # dormant chat still resolves
        "4210",   # one phone JID with two LIDs
        "9999",   # nothing at all
    ],
)
def test_find_chat_matches_the_legacy_algorithm(store, target):
    _seed_semantic_store(store)

    expected = _legacy_find_chat(store, ACCOUNT, target)
    actual = store.find_chat(ACCOUNT, target)

    if expected is None:
        assert actual is None
    else:
        assert actual is not None
        assert actual["id"] == expected["id"]
        assert actual["name"] == expected["name"]
        assert actual["displayName"] == expected["displayName"]


def test_a_prepared_snapshot_answers_every_id(store):
    _seed_semantic_store(store)
    index = store.prepare_chat_lookup(ACCOUNT)
    assert index.account == ACCOUNT
    assert len(index.chats) == len(
        store.list_chats(ACCOUNT, include_groups=False)
    )

    for target in ("4201", "4202", "4203", "4204", "4206", "4207", "4210"):
        assert store.find_chat(ACCOUNT, target) is not None

    store.clear_chat_lookup(ACCOUNT)
    # A cleared snapshot must fall back to a fresh read, not a stale one.
    assert store.find_chat(ACCOUNT, "4201") is not None


# ---------------------------------------------------------------------------
# 3. Large-store benchmark
# ---------------------------------------------------------------------------
def test_large_index_and_twenty_lookups_finish_under_half_a_second(store):
    target_names = _seed_large_store(store)

    started = time.perf_counter()
    store.prepare_chat_lookup(ACCOUNT)
    resolved = [store.find_chat(ACCOUNT, name) for name in target_names]
    elapsed = time.perf_counter() - started

    assert all(chat is not None for chat in resolved)
    assert elapsed < 0.5, f"index + 20 lookups took {elapsed:.3f}s"


def test_prepared_lookups_do_not_touch_sqlite(store):
    target_names = _seed_large_store(store)
    store.prepare_chat_lookup(ACCOUNT)

    counter = _count_queries(store)
    try:
        for name in target_names:
            assert store.find_chat(ACCOUNT, name) is not None
    finally:
        _stop_counting(store)

    assert counter["n"] == 0


def test_unprepared_lookups_run_a_constant_number_of_queries(store):
    target_names = _seed_large_store(store)
    store.clear_chat_lookup(ACCOUNT)

    counter = _count_queries(store)
    try:
        for name in target_names[:5]:
            assert store.find_chat(ACCOUNT, name) is not None
    finally:
        _stop_counting(store)

    # Four reads per lookup (chats, contacts, lid_map, message counts) — never
    # one per chat (the old code ran 5,092 alias queries on this store).
    assert 0 < counter["n"] <= 5 * 8


# ---------------------------------------------------------------------------
# 4. Concurrency
# ---------------------------------------------------------------------------
def test_four_threads_share_one_prepared_index(store):
    target_names = _seed_large_store(store)
    store.prepare_chat_lookup(ACCOUNT)

    def _resolve(name: str):
        return store.find_chat(ACCOUNT, name)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_resolve, target_names * 5))

    expected = [_resolve(name)["id"] for name in target_names * 5]
    assert [result["id"] for result in results] == expected


def test_orchestrator_lookups_are_not_serialised():
    class BarrierAPI:
        """Four lookups must be inside ``get_chat_by_name`` at once."""

        def __init__(self, parties: int):
            self.barrier = threading.Barrier(parties, timeout=3.0)

        def get_chat_by_name(self, name: str):
            self.barrier.wait()
            return {"id": f"chat-{name}", "name": str(name)}

    orchestrator = Orchestrator(BarrierAPI(4), None, None, None)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda internal_id: orchestrator._fetch_chat(internal_id),
                     range(1, 5))
        )

    # A surviving lookup lock would trip the barrier and surface as an error.
    assert all(ok for ok, _chat, _err in results)


def test_run_prepares_and_releases_the_index_once():
    class HookAPI:
        def __init__(self):
            self.prepared = 0
            self.cleared = 0

        def prepare_chat_lookup(self):
            self.prepared += 1
            return 3

        def clear_chat_lookup(self):
            self.cleared += 1

        def get_chat_by_name(self, name):
            return None

    api = HookAPI()
    logs: list = []
    orchestrator = Orchestrator(api, None, None, None, log_callback=logs.append)

    orchestrator.run_ids([])

    assert api.prepared == 1
    assert api.cleared == 1
    assert any("Chat index ready: 3 chat(s)" in line for line in logs)


def test_client_prepare_builds_the_store_snapshot(tmp_path):
    pytest.importorskip("neonize")
    from whatsapp.neonize_client import NeonizeClient

    client = NeonizeClient.from_config(
        {"whatsapp_api": {"provider": "neonize"}},
        session_name=ACCOUNT,
        state_dir=str(tmp_path),
    )
    client._ensured = True  # no socket needed for a local read
    client.store.upsert_chat(ACCOUNT, "9111@s.whatsapp.net", name="4201")
    client.store.upsert_message(
        ACCOUNT, "9111@s.whatsapp.net", "m1", timestamp=1, text="hi"
    )

    assert client.prepare_chat_lookup() == 1
    assert client.get_chat_by_name("4201")["id"] == "9111@s.whatsapp.net"

    client.clear_chat_lookup()
    assert client.store._run_index == {}
