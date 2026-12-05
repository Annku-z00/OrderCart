"""
tests/test_repeat_customer.py
=============================

A customer who orders again keeps the same WhatsApp chat: the seller renames it
with the new internal id and keeps the old one, so the title reads
``"15363 .15970"`` (three orders: ``"16888 .16889 .17116"``).  The conversation
then mixes the screenshots of several orders, and nothing in the data says
which of them belong to the id being collected now.

**The app does not guess.**  Such a chat is written as a ``REVIEW`` row — the
order shows up under *Needs review* in the Orders table with a ``REPEAT: N ids``
chip — the Notepad master list is left untouched, and no OCR is spent.  The
seller fills the id in himself (pencil in Orders, or the list by hand).

Pinned here:

* a title with several internal ids is recognised (dots, spaces, commas,
  dashes; a phone number in the title is not an id);
* the run flags it instead of writing an order id / name / address;
* the master list keeps its blank line and the state marks it processed, so a
  re-run does not append the row twice;
* a plain single-id chat is completely untouched (several orders → name);
* the lookup still resolves ``15970`` inside ``"15363 .15970"``.

Everything is mocked (fake API + OCR) — no network, no OCR, no OpenCV.
"""

from __future__ import annotations

from core.orchestrator import internal_ids_in_name
from output.writer import NotepadWriter
from state.state import StateStore
from whatsapp.api_client import WhatsAppAPIClient

from tests.test_duplicate_crops import CONFIG, build_orch
from tests.test_phase3 import FakeAPI, FakeOCR, make_message

#: The repeat chat from the report: two ids in one title.
CHAT_TITLE = "15363 .15970"
CHAT_ID = 15970

OLD_ORDER = "348800000000111111"
NEW_ORDER = "348800000000222222"

OCR_NEW = f"""ORDER DETAILS
Order ID #{NEW_ORDER}
Customer Name: Ravi Kumar
Delivery Address
12 MG Road
Pune 411001
Contact Number - 7418622538
"""

OCR_OLD = f"""ORDER DETAILS
Order ID #{OLD_ORDER}
Customer Name: Sunita Devi
Delivery Address
9 Station Road
Pune 411002
Contact Number - 7418622538
"""


def run_chat(tmp_path, title, images, internal_id=CHAT_ID, config=None):
    """Run one chat whose title is ``title``; ``images`` maps id -> OCR text."""
    chat = {"id": "c1", "name": title}
    api = FakeAPI(
        chats={key: chat for key in ("15363", "15970", "16888", "16889", "17116")},
        messages={"c1": [make_message(mid, image=True) for mid in images]},
        media={mid: text.encode("utf-8") for mid, text in images.items()},
    )
    notepad = NotepadWriter(str(tmp_path / "list.txt"), mode="index")
    orch = build_orch(tmp_path, api, FakeOCR(), notepad, config=config)
    logs: list[str] = []
    orch.log_callback = logs.append

    summary = orch.run(internal_id, internal_id)
    return summary.results[0], notepad, logs, orch


def master_list_value(notepad, internal_id: int) -> str:
    """The value on the chat's positional line ('' when the line is absent)."""
    lines = notepad._read_raw_lines()
    if len(lines) < internal_id:
        return ""
    return lines[internal_id - 1].strip()


# ---------------------------------------------------------------------------
# Reading the title
# ---------------------------------------------------------------------------
class TestChatTitleIds:
    def test_two_ids_in_a_title(self):
        assert internal_ids_in_name("15363 .15970") == [15363, 15970]

    def test_three_ids_in_a_title(self):
        assert internal_ids_in_name("16888 .16889 .17116") == [16888, 16889, 17116]

    def test_other_separators_the_seller_might_use(self):
        assert internal_ids_in_name("15363.15970") == [15363, 15970]
        assert internal_ids_in_name("15363, 15970") == [15363, 15970]
        assert internal_ids_in_name("15363 - 15970") == [15363, 15970]

    def test_a_plain_chat_has_one_id(self):
        assert internal_ids_in_name("12988") == [12988]
        assert internal_ids_in_name("12988 (Meesho)") == [12988]

    def test_a_phone_number_is_not_an_id(self):
        assert internal_ids_in_name("+91 75096 88620") == []
        assert internal_ids_in_name("") == []


# ---------------------------------------------------------------------------
# The report: flag it, do not guess
# ---------------------------------------------------------------------------
class TestRepeatChatIsFlagged:
    def test_the_row_is_flagged_not_filled(self, tmp_path):
        result, notepad, logs, _orch = run_chat(
            tmp_path, CHAT_TITLE, {"new": OCR_NEW, "old": OCR_OLD}
        )

        assert result.status == "REVIEW"
        assert result.order_id == ""
        assert result.order_ids == []
        assert result.review_reason == "REPEAT: 2 ids"
        assert result.written is True
        # The master list is the seller's to fill: nothing was written.
        assert master_list_value(notepad, CHAT_ID) == ""

    def test_the_terminal_says_what_to_do(self, tmp_path):
        _result, _notepad, logs, _orch = run_chat(
            tmp_path, CHAT_TITLE, {"new": OCR_NEW, "old": OCR_OLD}
        )

        assert any("REPEAT" in line for line in logs)
        assert any("check it yourself" in line for line in logs)

    def test_no_ocr_is_spent_on_a_repeat_chat(self, tmp_path):
        _result, _notepad, _logs, orch = run_chat(
            tmp_path, CHAT_TITLE, {"new": OCR_NEW, "old": OCR_OLD}
        )

        assert orch.failed_images == 0
        assert orch.no_id_images == 0

    def test_it_is_marked_processed_so_a_rerun_does_not_duplicate(self, tmp_path):
        _result, _notepad, _logs, orch = run_chat(
            tmp_path, CHAT_TITLE, {"new": OCR_NEW, "old": OCR_OLD}
        )

        assert orch.state is not None
        assert orch.state.is_processed(CHAT_ID) is True

    def test_three_ids_still_produce_one_review_row(self, tmp_path):
        result, _notepad, _logs, _orch = run_chat(
            tmp_path, "16888 .16889 .17116", {"new": OCR_NEW}, internal_id=17116
        )

        assert result.status == "REVIEW"
        assert result.review_reason == "REPEAT: 3 ids"


# ---------------------------------------------------------------------------
# Ordinary chats keep their behaviour
# ---------------------------------------------------------------------------
class TestSingleIdChatIsUntouched:
    def test_two_orders_in_a_plain_chat_are_both_kept(self, tmp_path):
        result, _notepad, _logs, _orch = run_chat(
            tmp_path, "15970", {"new": OCR_NEW, "old": OCR_OLD}
        )

        assert result.status != "REVIEW"
        assert result.order_ids == [NEW_ORDER, OLD_ORDER]

    def test_a_single_order_chat_writes_the_id(self, tmp_path):
        result, notepad, _logs, _orch = run_chat(tmp_path, "15970", {"new": OCR_NEW})

        assert result.order_id == NEW_ORDER
        assert result.status == "OK"
        assert master_list_value(notepad, CHAT_ID) == NEW_ORDER


# ---------------------------------------------------------------------------
# Lookup: "15970" must still find "15363 .15970"
# ---------------------------------------------------------------------------
class TestLookup:
    @staticmethod
    def _client(chats):
        client = WhatsAppAPIClient(
            base_url="http://localhost:3001",
            api_key="test-key",
            session_name="gg",
            chat_cache_ttl=0,
        )
        client.get_all_chats = lambda: chats            # type: ignore[method-assign]
        client._search_chats = lambda name: []          # type: ignore[method-assign]
        client.get_all_contacts = lambda: []            # type: ignore[method-assign]
        client._resolve_contact = lambda chat_id: None  # type: ignore[method-assign]
        return client

    def test_the_new_id_finds_the_combined_title(self):
        chat = {"id": "abc@c.us", "name": CHAT_TITLE}
        assert self._client([chat]).get_chat_by_name("15970") is chat

    def test_the_old_id_finds_the_same_chat(self):
        chat = {"id": "abc@c.us", "name": CHAT_TITLE}
        assert self._client([chat]).get_chat_by_name("15363") is chat

    def test_a_prefix_of_an_id_does_not_match(self):
        chat = {"id": "abc@c.us", "name": CHAT_TITLE}
        assert self._client([chat]).get_chat_by_name("1597") is None

    def test_a_group_chat_is_never_matched(self):
        chat = {"id": "g@c.us", "name": CHAT_TITLE, "isGroup": True}
        assert self._client([chat]).get_chat_by_name("15970") is None
