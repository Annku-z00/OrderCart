"""
tests/test_quoted_images.py
===========================

A customer who replies to a picture ("ye wala", "1st and last ka frame") leaves
that picture quoted **above** the reply.  WhatsApp keeps the quote even when
the original message was deleted from the chat, and WAHA exposes it on
``msg["replyTo"]`` — with its own ``media.url`` once the chat was fetched with
``downloadMedia=true``.

Chat 1935 is the real case: the replies quote ``IMG-20260313-WA0211.jpg``, a
picture that is no longer in the 15-message list, so the app only ever saw the
two pictures that were still standing as messages.

``extract_image_messages()`` now returns quoted pictures too, as synthetic
image messages keyed by the quoted hash.  The rules that must hold:

* a quoted picture is read like any other incoming picture;
* the same picture quoted by several replies is read once;
* a picture that is still in the chat **and** quoted is read once (the quote's
  bare hash and the message id's ``false_<chat>_`` prefix are the same id);
* a quote with no download url is skipped — there is nothing to read;
* a picture the *seller* sent is never read, even when quoted;
* the full pipeline (download → OCR → row) works from the quote alone.
"""

from __future__ import annotations

from tests.test_phase3 import (
    CONFIG,
    FakeAPI,
    FakeOCR,
    RecordingWriter,
    build_orchestrator,
)

#: The full order id, not the 6-digit window the older default kept.
CONFIG_FULL_ID = {
    **CONFIG,
    "extraction": {**CONFIG["extraction"], "order_id_truncate_length": 0},
}

ID_1935 = "353580116087865920"
ORDER_TEXT = f"Order ID: {ID_1935}"

TOP_PICTURE = "false_39110223867910@lid_ACB1386C643E015E5D4D383F9EDA8086"
QUOTED_HASH = "AC0BB22CED2BC32AE2FF2D83D310C000"


def _quote(url: str | None = (
    "http://localhost:3000/api/files/hello/AC0BB22CED2BC32AE2FF2D83D310C000.jpeg"
)):
    return {
        "id": QUOTED_HASH,
        "participant": "39110223867910@lid",
        "hasMedia": True,
        "media": {
            "url": url,
            "filename": "IMG-20260313-WA0211.jpg",
            "mimetype": "image/jpeg",
        },
        "_data": {
            "key": {"fromMe": False},
            "documentMessage": {"mimetype": "image/jpeg"},
        },
    }


def _reply(reply_to, body: str = "Ye mt bnana", msg_id: str = "reply-1"):
    return {
        "id": msg_id,
        "fromMe": False,
        "body": body,
        "replyTo": reply_to,
    }


def _picture(msg_id: str = TOP_PICTURE):
    return {
        "id": msg_id,
        "fromMe": False,
        "hasMedia": True,
        "media": {
            "url": f"http://localhost:3000/api/files/hello/{msg_id}.jpeg",
            "filename": "IMG-20260318-WA0816.jpg",
            "mimetype": "image/jpeg",
        },
    }


class TestExtractImageMessages:
    def test_a_quoted_picture_is_read(self):
        from whatsapp.api_client import extract_image_messages

        images = extract_image_messages([_reply(_quote())])

        assert [msg["id"] for msg in images] == [QUOTED_HASH]
        assert images[0]["media"]["mimetype"] == "image/jpeg"
        assert images[0]["_quoted"] is True

    def test_the_same_quote_in_two_replies_is_read_once(self):
        from whatsapp.api_client import extract_image_messages

        images = extract_image_messages([
            _reply(_quote(), msg_id="reply-1"),
            _reply(_quote(), msg_id="reply-2"),
        ])

        assert [msg["id"] for msg in images] == [QUOTED_HASH]

    def test_a_standing_picture_and_its_quote_are_one_picture(self):
        """``false_<chat>_<hash>`` and the quote's bare ``<hash>`` are one id."""
        from whatsapp.api_client import extract_image_messages

        quote = _quote()
        quote["id"] = "ACB1386C643E015E5D4D383F9EDA8086"

        images = extract_image_messages([_picture(TOP_PICTURE), _reply(quote)])

        assert len(images) == 1
        assert images[0]["id"] == TOP_PICTURE

    def test_a_quote_without_a_download_url_is_skipped(self):
        from whatsapp.api_client import extract_image_messages

        assert extract_image_messages([_reply(_quote(url=None))]) == []

    def test_a_quote_the_seller_sent_is_skipped(self):
        from whatsapp.api_client import extract_image_messages

        quote = _quote()
        quote["_data"]["key"] = {"fromMe": True}

        assert extract_image_messages([_reply(quote)]) == []

    def test_a_quote_with_a_top_level_outgoing_flag_is_skipped(self):
        """The local store exposes the flag at the top level."""
        from whatsapp.api_client import extract_image_messages

        quote = _quote()
        quote["fromMe"] = True

        assert extract_image_messages([_reply(quote)]) == []

    def test_a_quote_with_a_waha_nested_outgoing_id_is_skipped(self):
        from whatsapp.api_client import extract_image_messages

        quote = _quote()
        quote["id"] = {"id": QUOTED_HASH, "fromMe": True}

        assert extract_image_messages([_reply(quote)]) == []

    def test_a_quoted_video_is_not_a_picture(self):
        from whatsapp.api_client import extract_image_messages

        quote = _quote()
        quote["media"]["mimetype"] = "video/mp4"

        assert extract_image_messages([_reply(quote)]) == []

    def test_an_outgoing_picture_is_still_skipped(self):
        from whatsapp.api_client import extract_image_messages

        picture = _picture()
        picture["fromMe"] = True

        assert extract_image_messages([picture]) == []


class TestQuotedPictureInThePipeline:
    def test_the_order_id_is_read_from_a_quoted_picture(self, tmp_path):
        """Chat 1935 with no standing order screenshot, only the quoted one."""
        chat = {"id": "chat-12988", "name": "12988"}
        api = FakeAPI(
            chats={"12988": chat},
            messages={"chat-12988": [_reply(_quote())]},
            media={QUOTED_HASH: ORDER_TEXT.encode("utf-8")},
        )
        writer = RecordingWriter()
        orch = build_orchestrator(tmp_path, api, FakeOCR(), writer,
                                  config=CONFIG_FULL_ID)

        summary = orch.run(12988, 12988)

        assert summary.ok == 1
        assert len(writer.rows) == 1
        assert writer.rows[0][1]["order_id"] == ID_1935
        assert api.media_calls == [QUOTED_HASH]
        # The picture is cached under the quoted hash, so a reprocess reuses it.
        assert (tmp_path / "assets" / "12988" / f"{QUOTED_HASH}.jpg").is_file()

    def test_an_unquoted_chat_stays_unaffected(self, tmp_path):
        chat = {"id": "chat-12988", "name": "12988"}
        api = FakeAPI(
            chats={"12988": chat},
            messages={"chat-12988": [{"id": "m1", "fromMe": False,
                                      "body": "hello"}]},
        )
        writer = RecordingWriter()
        orch = build_orchestrator(tmp_path, api, FakeOCR(), writer,
                                  config=CONFIG_FULL_ID)

        summary = orch.run(12988, 12988)

        assert summary.ok == 0
        assert api.media_calls == []
