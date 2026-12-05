"""
tests/test_neonize_store.py
===========================

The neonize transport writes its history into two local SQLite files and the
scan reads them back.  These tests use synthetic protobuf events only — no
network, no paired phone — so they stay in the fast suite.
"""

from __future__ import annotations

import os
import sqlite3

import pytest

pytest.importorskip("neonize")

from neonize.proto.waCommon.WACommon_pb2 import MessageKey  # noqa: E402
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import (  # noqa: E402
    ContextInfo,
    ExtendedTextMessage,
    ImageMessage,
    Message,
    ProtocolMessage,
)
from neonize.proto.waHistorySync.WAWebProtobufsHistorySync_pb2 import (  # noqa: E402
    Conversation,
    HistorySync,
)
from neonize.proto.waWeb.WAWebProtobufsWeb_pb2 import WebMessageInfo  # noqa: E402

from whatsapp.neonize_client import (  # noqa: E402
    NeonizeClient,
    NeonizeSession,
    qr_png_data_url,
)
from whatsapp.neonize_store import (  # noqa: E402
    NeonizeStore,
    describe_e2e_message,
    neonize_db_path,
    unwrap_edited_message,
)

ACCOUNT = "hello"
CHAT_JID = "917509688620@s.whatsapp.net"
OWN_JID = "917877981553@s.whatsapp.net"
PN_JID = "918740023243@s.whatsapp.net"
LID_CHAT_JID = "66645292789868@lid"


def _history_sync() -> HistorySync:
    conv = Conversation()
    conv.ID = CHAT_JID
    conv.name = "16766"
    conv.lastMsgTimestamp = 1700000000

    text_msg = conv.messages.add().message
    text_msg.key.remoteJID = CHAT_JID
    text_msg.key.ID = "TEXT1"
    text_msg.key.fromMe = False
    text_msg.messageTimestamp = 1700000000
    text_msg.message.conversation = "Order Id: 3420026566347011"

    image_msg = conv.messages.add().message
    image_msg.key.remoteJID = CHAT_JID
    image_msg.key.ID = "IMG1"
    image_msg.key.fromMe = False
    image_msg.messageTimestamp = 1700000005
    image_msg.message.imageMessage.mimetype = "image/jpeg"
    image_msg.message.imageMessage.fileLength = 2048

    data = HistorySync()
    data.syncType = HistorySync.FULL
    data.progress = 100
    data.conversations.append(conv)
    return data


@pytest.fixture()
def store(tmp_path):
    st = NeonizeStore(str(tmp_path))
    yield st
    st.close()


def _wal_mode(path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()


class TestLocalFiles:
    def test_the_two_state_files_exist_in_wal_mode(self, store, tmp_path):
        assert (tmp_path / "wa_session.db").exists()
        assert (tmp_path / "wa_messages.db").exists()
        assert _wal_mode(tmp_path / "wa_session.db") == "wal"
        assert _wal_mode(tmp_path / "wa_messages.db") == "wal"

    def test_rows_are_upserted_not_duplicated(self, store):
        store.ingest_history_sync(ACCOUNT, _history_sync())
        store.ingest_history_sync(ACCOUNT, _history_sync())
        messages = store.get_messages(ACCOUNT, CHAT_JID, 50)
        assert len(messages) == 2


class TestHistoryIngestion:
    def test_chats_and_messages_are_read_back_newest_first(self, store):
        store.ingest_history_sync(ACCOUNT, _history_sync())
        chats = store.list_chats(ACCOUNT)
        assert len(chats) == 1
        assert chats[0]["jid"] == CHAT_JID
        assert chats[0]["name"] == "16766"

        messages = store.get_messages(ACCOUNT, CHAT_JID, 50)
        assert [m["id"] for m in messages] == ["IMG1", "TEXT1"]
        text = messages[1]
        assert text["body"] == "Order Id: 3420026566347011"
        image = messages[0]
        assert image["type"] == "image"
        assert image["media"]["mimetype"] == "image/jpeg"

    def test_group_chats_are_listed_but_never_matched(self, store):
        store.upsert_chat(ACCOUNT, "120363000@g.us", name="16766", is_group=True)
        assert store.find_chat(ACCOUNT, "16766") is None


class TestChatMatching:
    def test_exact_saved_name_match(self, store):
        store.ingest_history_sync(ACCOUNT, _history_sync())
        chat = store.find_chat(ACCOUNT, "16766")
        assert chat is not None
        assert chat["id"] == CHAT_JID

    def test_relaxed_whole_word_match(self, store):
        store.upsert_chat(ACCOUNT, CHAT_JID, name="12988 (Meesho)")
        assert store.find_chat(ACCOUNT, "12988")["id"] == CHAT_JID
        # A prefix is never a whole-word match.
        assert store.find_chat(ACCOUNT, "1298") is None

    def test_address_book_fallback_when_no_chat_row_exists(self, store):
        store.upsert_contact(
            ACCOUNT, CHAT_JID, full_name="16767", push_name="Priya"
        )
        chat = store.find_chat(ACCOUNT, "16767")
        assert chat is not None
        assert chat["id"] == CHAT_JID
        assert chat["name"] == "16767"

    def test_a_duplicate_contact_with_messages_wins(self, store):
        store.upsert_contact(ACCOUNT, CHAT_JID, full_name="16768")
        store.upsert_contact(ACCOUNT, "919999999999@s.whatsapp.net", full_name="16768")
        store.upsert_message(
            ACCOUNT, "919999999999@s.whatsapp.net", "M1",
            timestamp=1700000000, msg_type="text", text="hi",
        )
        chat = store.find_chat(ACCOUNT, "16768")
        assert chat["id"] == "919999999999@s.whatsapp.net"


class TestLidAliases:
    """A saved name is on the phone JID; the messages are under the LID."""

    def test_lid_chat_resolves_to_the_saved_contact_name(self, store):
        store.upsert_contact(ACCOUNT, PN_JID, full_name="12988")
        store.upsert_lid_mapping(ACCOUNT, LID_CHAT_JID, PN_JID)
        store.upsert_chat(ACCOUNT, LID_CHAT_JID)
        store.upsert_message(
            ACCOUNT, LID_CHAT_JID, "L1",
            timestamp=1700000000, msg_type="text",
            text="Order Id: 3420026566347011",
        )

        chat = store.find_chat(ACCOUNT, "12988")
        assert chat is not None
        assert chat["id"] == LID_CHAT_JID
        assert chat["name"] == "12988"
        assert store.count_messages(ACCOUNT, chat["id"]) == 1

    def test_live_lid_chat_beats_the_empty_phone_chat(self, store):
        store.upsert_contact(ACCOUNT, PN_JID, full_name="12988")
        store.upsert_lid_mapping(ACCOUNT, LID_CHAT_JID, PN_JID)
        store.upsert_chat(ACCOUNT, PN_JID, name="12988")
        store.upsert_chat(ACCOUNT, LID_CHAT_JID)
        store.upsert_message(
            ACCOUNT, LID_CHAT_JID, "L1",
            timestamp=1700000000, msg_type="text", text="hi",
        )

        chat = store.find_chat(ACCOUNT, "12988")
        assert chat["id"] == LID_CHAT_JID
        assert store.count_messages(ACCOUNT, chat["id"]) == 1

    def test_messages_are_read_through_the_phone_alias(self, store):
        # The chat resolved to the phone JID, but the messages live under the
        # LID chat.  Reading the phone JID must still surface them (the run
        # used to report "0 messages in the WhatsApp engine" for exactly this).
        store.upsert_lid_mapping(ACCOUNT, LID_CHAT_JID, PN_JID)
        store.upsert_message(
            ACCOUNT, LID_CHAT_JID, "L1",
            timestamp=1700000000, msg_type="text",
            text="Order Id: 3420026566347011",
        )

        assert store.count_messages(ACCOUNT, PN_JID) == 1
        messages = store.get_messages(ACCOUNT, PN_JID, 50)
        assert [m["id"] for m in messages] == ["L1"]

    def test_aliases_are_imported_from_the_paired_device_db(self, store, tmp_path):
        db_path = neonize_db_path(str(tmp_path), ACCOUNT)
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        con = sqlite3.connect(db_path)
        try:
            con.execute("CREATE TABLE whatsmeow_lid_map (lid TEXT, pn TEXT)")
            con.execute(
                "INSERT INTO whatsmeow_lid_map (lid, pn) VALUES (?, ?)",
                ("66645292789868", "918740023243"),
            )
            con.commit()
        finally:
            con.close()

        store.upsert_contact(ACCOUNT, PN_JID, full_name="12988")
        store.upsert_chat(ACCOUNT, LID_CHAT_JID)
        store.upsert_message(
            ACCOUNT, LID_CHAT_JID, "L1",
            timestamp=1700000000, msg_type="text", text="hi",
        )

        chat = store.find_chat(ACCOUNT, "12988")
        assert chat is not None
        assert chat["id"] == LID_CHAT_JID
        assert store.count_messages(ACCOUNT, chat["id"]) == 1

    def test_history_sync_lid_mapping_is_ingested(self, store):
        data = HistorySync()
        mapping = data.phoneNumberToLidMappings.add()
        mapping.pnJID = PN_JID
        mapping.lidJID = LID_CHAT_JID
        store.ingest_history_sync(ACCOUNT, data)

        store.upsert_contact(ACCOUNT, PN_JID, full_name="12988")
        store.upsert_chat(ACCOUNT, LID_CHAT_JID)
        store.upsert_message(
            ACCOUNT, LID_CHAT_JID, "L1",
            timestamp=1700000000, msg_type="text", text="hi",
        )

        chat = store.find_chat(ACCOUNT, "12988")
        assert chat is not None
        assert chat["id"] == LID_CHAT_JID


class TestQuotedImages:
    def _quoted_picture_reply(self, stanza_id: str, participant: str,
                              reply_from_me: bool = False) -> WebMessageInfo:
        reply = WebMessageInfo()
        reply.key.remoteJID = CHAT_JID
        reply.key.ID = "REPLY1"
        reply.key.fromMe = reply_from_me
        reply.messageTimestamp = 1700000006
        inner = reply.message.extendedTextMessage
        inner.text = "ye wala"
        inner.contextInfo.stanzaID = stanza_id
        if participant:
            inner.contextInfo.participant = participant
        inner.contextInfo.quotedMessage.imageMessage.mimetype = "image/jpeg"
        return reply

    def test_a_quoted_picture_is_stored_and_surfaced_as_reply_to(self, store):
        reply = self._quoted_picture_reply("QUOTED1", "")

        store._store_web_message(ACCOUNT, CHAT_JID, reply)

        rows = store.get_messages(ACCOUNT, CHAT_JID, 50)
        reply_row = next(r for r in rows if r["id"] == "REPLY1")
        assert reply_row["replyTo"]["id"] == "QUOTED1"
        assert reply_row["replyTo"]["media"]["url"].startswith("neonize://")
        # The quoted blob is downloadable through the same path.
        assert store.get_proto(ACCOUNT, CHAT_JID, "QUOTED1")

    def test_a_seller_picture_quoted_by_a_customer_is_never_extracted(self, store):
        """The quote inherits the quoted sender, not the customer's reply."""
        from whatsapp.api_client import extract_image_messages

        store.upsert_account(ACCOUNT, jid=OWN_JID)
        store._store_web_message(
            ACCOUNT, CHAT_JID,
            self._quoted_picture_reply("SELLER_PIC", OWN_JID),
        )

        rows = store.get_messages(ACCOUNT, CHAT_JID, 50)
        reply_row = next(r for r in rows if r["id"] == "REPLY1")
        assert reply_row["replyTo"]["fromMe"] is True
        assert extract_image_messages(rows) == []

    def test_a_customer_picture_quoted_by_the_seller_is_still_extracted(self, store):
        from whatsapp.api_client import extract_image_messages

        store.upsert_account(ACCOUNT, jid=OWN_JID)
        store._store_web_message(
            ACCOUNT, CHAT_JID,
            self._quoted_picture_reply(
                "CUSTOMER_PIC", CHAT_JID, reply_from_me=True,
            ),
        )

        rows = store.get_messages(ACCOUNT, CHAT_JID, 50)
        reply_row = next(r for r in rows if r["id"] == "REPLY1")
        assert reply_row["replyTo"]["fromMe"] is False
        assert [m["id"] for m in extract_image_messages(rows)] == ["CUSTOMER_PIC"]


class TestMessageDescription:
    def test_image_defaults_to_jpeg_when_the_payload_has_no_mime(self):
        message = Message()
        message.imageMessage.fileLength = 10
        desc = describe_e2e_message(message)
        assert desc["msg_type"] == "image"
        assert desc["mimetype"] == "image/jpeg"

    def test_extended_text_carries_its_text(self):
        message = Message()
        message.extendedTextMessage.text = "hello"
        desc = describe_e2e_message(message)
        assert desc["msg_type"] == "text"
        assert desc["text"] == "hello"

    def _edited_image(self) -> Message:
        inner = Message()
        inner.imageMessage.mimetype = "image/jpeg"
        inner.imageMessage.caption = "Order ID"
        inner.imageMessage.fileLength = 39811
        envelope = Message()
        envelope.protocolMessage.type = ProtocolMessage.MESSAGE_EDIT
        envelope.protocolMessage.editedMessage.CopyFrom(inner)
        return envelope

    def test_edited_image_is_classified_as_image(self):
        desc = describe_e2e_message(self._edited_image())
        assert desc["msg_type"] == "image"
        assert desc["mimetype"] == "image/jpeg"
        assert desc["text"] == "Order ID"
        assert desc["file_length"] == 39811

    def test_edited_image_keeps_the_full_envelope_proto(self):
        envelope = self._edited_image()
        desc = describe_e2e_message(envelope)
        # The stored proto is the whole message (download needs the envelope
        # + messageContextInfo), not the unwrapped inner image alone.
        assert desc["proto"] == envelope.SerializeToString()
        # Decoding it back yields the envelope, still EDIT-wrapped.
        reparsed = Message.FromString(desc["proto"])
        assert reparsed.protocolMessage.type == ProtocolMessage.MESSAGE_EDIT
        assert reparsed.protocolMessage.editedMessage.imageMessage.caption == "Order ID"

    def test_plain_image_is_unchanged(self):
        message = Message()
        message.imageMessage.mimetype = "image/png"
        desc = describe_e2e_message(message)
        assert desc["msg_type"] == "image"
        assert desc["mimetype"] == "image/png"

    def test_revoke_is_not_promoted_to_media(self):
        envelope = Message()
        envelope.protocolMessage.type = ProtocolMessage.REVOKE
        assert describe_e2e_message(envelope)["msg_type"] == "text"


class TestEditedMediaDownload:
    def test_download_unwrap_hands_back_the_inner_message(self):
        envelope = Message()
        envelope.protocolMessage.type = ProtocolMessage.MESSAGE_EDIT
        envelope.protocolMessage.editedMessage.imageMessage.mimetype = "image/jpeg"
        envelope.protocolMessage.editedMessage.imageMessage.caption = "Order ID"
        unwrapped = unwrap_edited_message(envelope)
        assert unwrapped.HasField("imageMessage")
        assert unwrapped.imageMessage.caption == "Order ID"

    def test_download_unwrap_leaves_a_normal_message_alone(self):
        message = Message()
        message.imageMessage.mimetype = "image/jpeg"
        assert unwrap_edited_message(message) is message

    def test_download_unwrap_ignores_a_revoke(self):
        envelope = Message()
        envelope.protocolMessage.type = ProtocolMessage.REVOKE
        assert unwrap_edited_message(envelope) is envelope


class TestClientAdapter:
    def test_from_config_reads_the_local_store_without_pairing(self, tmp_path, monkeypatch):
        st = NeonizeStore(str(tmp_path / "state"))
        st.ingest_history_sync(ACCOUNT, _history_sync())
        st.close()

        client = NeonizeClient.from_config(
            {"whatsapp_api": {"provider": "neonize", "accounts": [
                {"name": ACCOUNT, "label": ACCOUNT, "enabled": True},
            ]}},
            session_name=ACCOUNT,
            state_dir=str(tmp_path / "state"),
        )
        client._ensured = True          # no socket needed for a local read
        assert client.provider == "neonize"
        chat = client.get_chat_by_name("16766")
        assert chat["id"] == CHAT_JID
        assert len(client.get_messages(CHAT_JID, limit=50)) == 2
        assert client.session.download_workers == 4

    def test_download_media_uses_the_stored_protobuf(self, tmp_path, monkeypatch):
        st = NeonizeStore(str(tmp_path / "state"))
        st.ingest_history_sync(ACCOUNT, _history_sync())
        st.close()

        client = NeonizeClient.from_config(
            {"whatsapp_api": {"provider": "neonize"}},
            session_name=ACCOUNT,
            state_dir=str(tmp_path / "state"),
        )
        client._ensured = True

        class FakeSession:
            downloaded = b""

            def download(self, proto: bytes) -> bytes:
                self.downloaded = proto
                return b"\xff\xd8\xff jpeg-bytes"

        fake = FakeSession()
        monkeypatch.setattr(client, "session", fake)
        data = client.download_media({"id": "IMG1", "chatId": CHAT_JID})
        assert data.startswith(b"\xff\xd8\xff")
        assert fake.downloaded

    def test_download_semaphore_is_sized_by_processing_config(self, tmp_path):
        client = NeonizeClient.from_config(
            {
                "whatsapp_api": {"provider": "neonize"},
                "processing": {"ocr_workers": 2},
            },
            session_name=ACCOUNT,
            state_dir=str(tmp_path / "state"),
        )
        assert client.session.download_workers == 2
        assert client.session.download_sem._value == 2


class TestDeleteAccount:
    def test_deleting_an_account_clears_every_row_it_owns(self, store):
        store.ingest_history_sync(ACCOUNT, _history_sync())
        store.upsert_account(ACCOUNT, status="WORKING")
        store.upsert_account("other", status="WORKING")
        assert store.list_chats(ACCOUNT)
        assert store.get_messages(ACCOUNT, CHAT_JID, 50)

        assert store.delete_account(ACCOUNT) is True
        assert store.get_account(ACCOUNT) == {}
        assert store.list_chats(ACCOUNT) == []
        assert store.get_messages(ACCOUNT, CHAT_JID, 50) == []
        # A different account is untouched.
        assert store.get_account("other")["status"] == "WORKING"
        # A second delete has nothing left to remove.
        assert store.delete_account(ACCOUNT) is False

    def test_delete_session_removes_the_paired_device_db(self, tmp_path):
        state = str(tmp_path / "state")
        st = NeonizeStore(state)
        st.ingest_history_sync(ACCOUNT, _history_sync())
        st.upsert_account(ACCOUNT, status="SCAN_QR_CODE")
        st.close()

        db_path = neonize_db_path(state, ACCOUNT)
        with open(db_path, "wb") as handle:
            handle.write(b"paired-device-database")

        client = NeonizeClient.from_config(
            {"whatsapp_api": {"provider": "neonize", "accounts": [
                {"name": ACCOUNT, "label": ACCOUNT, "enabled": True},
            ]}},
            session_name=ACCOUNT,
            state_dir=state,
        )
        assert client.delete_session(ACCOUNT) is True
        assert not os.path.exists(db_path)
        assert client.store.get_account(ACCOUNT) == {}
        assert all(s["name"] != ACCOUNT for s in client.list_sessions())
        assert client.delete_session("") is False

    def test_each_account_gets_its_own_paired_device_db(self, tmp_path):
        """gg and hello must never open the same neonize SQLite file."""
        state = str(tmp_path / "state")
        gg = neonize_db_path(state, "gg")
        hello = neonize_db_path(state, "hello")

        assert gg != hello
        assert os.path.dirname(gg) == os.path.dirname(hello)
        # The name carries a hash suffix so Sales/sales and a+b/a_b cannot
        # collide on a case-insensitive Windows file system.
        assert os.path.basename(gg).startswith("gg-")
        assert os.path.basename(hello).startswith("hello-")
        assert os.path.basename(gg).endswith(".db")
        assert os.path.basename(hello).endswith(".db")
        assert os.path.dirname(gg) == os.path.join(state, "neonize")


class TestQr:
    def test_pairing_payload_renders_as_a_png_data_url(self):
        url = qr_png_data_url(b"https://wa.me/settings/linked_devices#test")
        assert url is not None
        assert url.startswith("data:image/png;base64,")


class TestPairEvents:
    """The QR modal closes on the transport event, not on a polling tick."""

    def test_pair_success_marks_working_and_notifies_the_ui(
        self, tmp_path, monkeypatch
    ):
        import whatsapp.neonize_client as neonize_client

        linked = []
        monkeypatch.setattr(neonize_client, "_fire_linked", linked.append)
        session = NeonizeSession("gg", state_dir=str(tmp_path / "state"))
        try:
            session._on_pair_status(
                None, type("PairStatus", (), {"Status": 2, "Error": ""})()
            )
            assert session.status == "WORKING"
            assert session.logged_in.is_set()
            assert session.last_error == ""
            # The phone scanned the code, but the socket is not logged in yet:
            # the modal shows "pairing", it closes on ConnectedEv.
            assert session.qr_state == "pairing"
            assert linked == []
            session.status = "SCAN_QR_CODE"
            session._on_connected(None, None)
            assert session.qr_state == "linked"
            assert linked == ["gg"]
        finally:
            session.store.close()

    def test_pair_failure_keeps_the_real_error(self, tmp_path):
        session = NeonizeSession("hello", state_dir=str(tmp_path / "state"))
        try:
            session._on_pair_status(
                None,
                type("PairStatus", (), {
                    "Status": 1,
                    "Error": "device removed from phone",
                })(),
            )
            assert session.status == "ERROR"
            assert session.last_error == "device removed from phone"
        finally:
            session.store.close()
