"""
tests/test_duplicate_crops.py
=============================

Regression tests for **the same order sent twice**: a chat where the customer
sent one screenshot of the whole Meesho order screen and one *cropped* copy.

The crop keeps the **leading** digits of the order id, so it is not a second
order — it is the head of the id that is already in the chat::

    image 1 -> 348864396913126080   (full id)
    image 2 -> 34886439691          (the same id, cut at the back)

Counting those as two orders made the chat a *multi-order* chat, and a
multi-order chat deliberately never writes an order id (one id of several would
read like a single-order chat).  So the seller's master list got the customer's
name ``sachin`` instead of the order id — a readable order was lost (chat
16799).  These tests pin the rule that fixes it:

* a crop that is the prefix of a full id in the same chat **collapses** into it,
  one order, the order id goes on the line, nothing is flagged;
* the name / address seen only on the cropped screenshot are not lost;
* a crop that matches **no** full id stays an order of its own;
* two genuinely different ids are still a multi-order chat;
* the exported master list and the in-place fill agree.

Everything is mocked (fake API + OCR) — no network, no OCR, no OpenCV.
"""

from __future__ import annotations

import pytest

from core.orchestrator import Orchestrator
from extractor.rules import Rules
from output.writer import (
    NotepadWriter,
    collapse_duplicate_crops,
    master_list_value,
)
from state.state import StateStore

from tests.test_phase3 import FakeAPI, FakeOCR, make_message

#: The chat id of the real report, so the test name reads like the bug.
CHAT_ID = 16799

FULL_ID = "348864396913126080"
CROP_ID = "34886439691"  # the leading digits of FULL_ID

CONFIG = {
    "whatsapp_api": {"provider": "waha", "base_url": "http://localhost:3000"},
    "extraction": {
        "order_id_labels": ["Order ID", "Order #"],
        "name_labels": ["Customer Name", "Name"],
        "address_labels": ["Address"],
        # The shipped config: write the id exactly as it appears.
        "order_id_truncate_length": 0,
        "order_id_truncate_from": "first",
        "multi_order_output": True,
        "truncated_id_min_digits": 6,
        "cropped_id_is_complete": True,
        "collect": "all",
        "min_unlabelled_id_digits": 16,
        "max_unlabelled_id_digits": 18,
        "list_page_max_candidates": 3,
        "require_order_id_label": True,
        "full_id_min_digits": 16,
        "max_labelled_id_digits": 18,
        "partial_id_prefix": True,
    },
    "ocr": {"upscale_factor": 1},
    "output": {"default_file": "orders.txt", "date_format": "%Y-%m-%d %H:%M:%S"},
    "processing": {"delay_between_chats": 0, "max_retries": 1, "retry_backoff": 0},
}

OCR_FULL = f"""ORDER DETAILS
Order ID #{FULL_ID}
Customer Name: sachin
Delivery Address
12 MG Road
Pune 411001
Contact Number - 7418622538
"""

OCR_CROP = f"""ORDER DETAILS
Order ID #{CROP_ID}
Out for Delivery
Contact Number - 7418622538
"""

#: The same crop on a config without ``cropped_id_is_complete``: the parser
#: marks it ``TRUNC`` (a real review candidate) instead of a plain id.
OCR_CROP_TRUNC = f"""ORDER DETAILS
Order ID #{CROP_ID}...
Out for Delivery
"""


def build_orch(tmp_path, api, ocr, notepad, writer=None, config=None):
    """An orchestrator wired to the fakes, with ``notepad`` as the master list."""
    from output.csv_writer import CSVWriter

    config = config or CONFIG
    return Orchestrator(
        api_client=api,
        ocr_engine=ocr,
        writer=writer or CSVWriter(str(tmp_path / "orders.csv")),
        state=StateStore(str(tmp_path / "state.db")),
        rules=Rules.from_config(config),
        config=config,
        assets_dir=str(tmp_path / "assets"),
        logs_dir=str(tmp_path / "logs"),
        review_dir=str(tmp_path / "review"),
        notepad_writer=notepad,
    )


def run_chat(tmp_path, images: dict, config=None) -> tuple:
    """Run one chat built from ``{message_id: ocr text}``.

    Returns ``(result, notepad_writer, logs)`` - the writer lets the caller
    read the master list on disk exactly as the seller sees it.
    """
    chat = {"id": "c1", "name": str(CHAT_ID)}
    api = FakeAPI(
        chats={str(CHAT_ID): chat},
        messages={"c1": [make_message(mid, image=True) for mid in images]},
        media={mid: text.encode("utf-8") for mid, text in images.items()},
    )
    list_path = tmp_path / "list.txt"
    notepad = NotepadWriter(str(list_path), mode="index")
    orch = build_orch(tmp_path, api, FakeOCR(), notepad, config=config)
    logs: list[str] = []
    orch.log_callback = logs.append

    summary = orch.run(CHAT_ID, CHAT_ID)
    return summary.results[0], notepad, logs


def _value_on_the_line(notepad: NotepadWriter) -> str:
    """The value the master list holds on the chat's own (positional) line."""
    lines = notepad._read_raw_lines()
    assert len(lines) >= CHAT_ID, "the index list must be padded to the chat id"
    return lines[CHAT_ID - 1].strip()


# ---------------------------------------------------------------------------
# The real report: two screenshots, one order
# ---------------------------------------------------------------------------
class TestSameOrderSentTwice:
    def test_the_order_id_wins_over_the_name(self, tmp_path):
        """Chat 16799: the full id must be written, not the customer name."""
        result, notepad, logs = run_chat(
            tmp_path, {"p1": OCR_FULL, "p2": OCR_CROP}
        )

        assert result.order_ids == [FULL_ID]
        assert result.order_id == FULL_ID
        assert _value_on_the_line(notepad) == FULL_ID
        # One order is not a multi-order chat: no warning, no review flag.
        assert result.review_reason == ""
        assert result.ambiguous is False
        assert not [line for line in logs if "MULTI" in line]

    def test_the_two_screenshots_collapse_to_one_order(self, tmp_path):
        """One screenshot pair must not become a two-order chat."""
        result, notepad, _logs = run_chat(
            tmp_path, {"p1": OCR_FULL, "p2": OCR_CROP}
        )

        assert result.order_ids == [FULL_ID]
        assert CROP_ID not in result.order_ids
        assert result.order_id == FULL_ID
        # The chat's own line carries one value, and the crop did not get a
        # line of its own anywhere in the list.
        lines = [line.strip() for line in notepad._read_raw_lines()]
        assert lines[CHAT_ID - 1] == FULL_ID
        assert CROP_ID not in lines

    def test_the_crop_order_does_not_lose_the_name(self, tmp_path):
        """The name is only on the cropped screenshot — it must survive."""
        result, _notepad, _logs = run_chat(
            tmp_path, {"p1": OCR_CROP, "p2": OCR_FULL}
        )

        assert result.order_ids == [FULL_ID]
        assert result.name == "sachin"

    def test_the_output_rows_carry_one_order(self, tmp_path):
        _result, notepad, _logs = run_chat(
            tmp_path, {"p1": OCR_FULL, "p2": OCR_CROP}
        )

        assert notepad._read_raw_lines()[CHAT_ID - 1].strip() == FULL_ID

    def test_a_collapsed_trunc_crop_is_not_routed_to_review(self, tmp_path):
        """A TRUNC crop that collapses leaves a whole id - nothing to review."""
        config = {
            **CONFIG,
            "extraction": {**CONFIG["extraction"], "cropped_id_is_complete": False},
        }
        result, _notepad, _logs = run_chat(
            tmp_path, {"p1": OCR_FULL, "p2": OCR_CROP_TRUNC}, config=config
        )

        assert result.order_ids == [FULL_ID]
        assert result.partial is False
        assert result.review_path is None

    def test_a_trunc_crop_alone_is_still_reviewed(self, tmp_path):
        """The crop collapse must not silence a genuinely cut-off chat."""
        config = {
            **CONFIG,
            "extraction": {**CONFIG["extraction"], "cropped_id_is_complete": False},
        }
        result, _notepad, _logs = run_chat(
            tmp_path, {"p1": OCR_CROP_TRUNC}, config=config
        )

        assert result.order_ids == []
        assert result.order_id.upper().startswith("TRUNC:")
        assert result.partial is True
        assert result.review_path is not None


# ---------------------------------------------------------------------------
# The same chat in the "fill" layout
# ---------------------------------------------------------------------------
class TestFillLayout:
    def test_fill_writes_the_id_next_to_the_chat_id(self, tmp_path):
        chat = {"id": "c1", "name": str(CHAT_ID)}
        api = FakeAPI(
            chats={str(CHAT_ID): chat},
            messages={"c1": [make_message("p1", image=True),
                             make_message("p2", image=True)]},
            media={"p1": OCR_FULL.encode("utf-8"),
                   "p2": OCR_CROP.encode("utf-8")},
        )
        path = tmp_path / "list.txt"
        path.write_text(f"{CHAT_ID}\n", encoding="utf-8")
        notepad = NotepadWriter(str(path), mode="fill")
        orch = build_orch(tmp_path, api, FakeOCR(), notepad)

        orch.run(CHAT_ID, CHAT_ID)

        assert path.read_text(encoding="utf-8").strip() == (
            f"{CHAT_ID}\t{FULL_ID}"
        )
        assert notepad.last_notice == ""


# ---------------------------------------------------------------------------
# The shared rule itself
# ---------------------------------------------------------------------------
class TestCollapseDuplicateCrops:
    def test_a_prefix_crop_collapses_into_the_full_id(self):
        rows = [
            {"value": FULL_ID, "status": "OK", "name": "sachin", "address": ""},
            {"value": CROP_ID, "status": "OK", "name": "", "address": ""},
        ]
        assert collapse_duplicate_crops(rows) == [
            {"value": FULL_ID, "status": "OK", "name": "sachin", "address": ""}
        ]

    def test_a_trunc_prefixed_crop_collapses_too(self):
        rows = [
            {"value": FULL_ID, "status": "OK", "name": "", "address": ""},
            {"value": f"TRUNC:{CROP_ID}", "status": "TRUNC"},
        ]
        kept = collapse_duplicate_crops(rows)
        assert [row["value"] for row in kept] == [FULL_ID]

    def test_the_crop_never_overwrites_a_known_name(self):
        rows = [
            {"value": FULL_ID, "status": "OK", "name": "sachin", "address": ""},
            {"value": CROP_ID, "status": "OK", "name": "someone else",
             "address": "1 Other Road"},
        ]
        kept = collapse_duplicate_crops(rows)
        assert kept[0]["name"] == "sachin"
        # The address was only on the crop, so it fills the gap.
        assert kept[0]["address"] == "1 Other Road"

    def test_a_crop_matching_no_full_id_stays_its_own_order(self):
        """It may be a different order whose screenshot was cut — never drop it."""
        rows = [
            {"value": FULL_ID, "status": "OK"},
            {"value": "34199930808", "status": "OK"},
        ]
        kept = collapse_duplicate_crops(rows)
        assert [row["value"] for row in kept] == [FULL_ID, "34199930808"]

    def test_two_different_full_ids_stay_two_orders(self):
        rows = [
            {"value": FULL_ID, "status": "OK"},
            {"value": "348657886798916800", "status": "OK"},
        ]
        assert collapse_duplicate_crops(rows) == rows

    def test_only_short_rows_stay_untouched(self):
        rows = [
            {"value": "34199930808", "status": "OK"},
            {"value": "34200012345", "status": "OK"},
        ]
        assert collapse_duplicate_crops(rows) == rows

    def test_the_rule_can_be_switched_off(self):
        rows = [
            {"value": FULL_ID, "status": "OK"},
            {"value": CROP_ID, "status": "OK"},
        ]
        assert collapse_duplicate_crops(rows, 0) == rows

    @pytest.mark.parametrize("crop", ["34886439691", "348864396913", "3488"])
    def test_any_cut_point_of_the_same_id_collapses(self, crop):
        rows = [
            {"value": FULL_ID, "status": "OK"},
            {"value": crop, "status": "OK"},
        ]
        assert [row["value"] for row in collapse_duplicate_crops(rows)] == [FULL_ID]

    @pytest.mark.parametrize("short_id", ["34886439691312", "348864396913"])
    def test_a_short_whole_id_also_owns_its_crop(self, short_id):
        """Nothing reaches 16 digits: the longest id still owns the crop.

        A Meesho id can be shorter than the band, and with
        ``cropped_id_is_complete`` on the parser accepts it as a whole id — so
        a chat holding only ``34886439691312`` and its crop is one order, not
        a two-order chat that has to fall back to the name.
        """
        rows = [
            {"value": short_id, "status": "OK"},
            {"value": CROP_ID, "status": "OK"},
        ]
        assert [row["value"] for row in collapse_duplicate_crops(rows)] == [short_id]

    def test_the_longest_row_owns_whatever_the_order_of_the_rows(self):
        """``348864`` is a crop of ``34886439691`` too — the longer id wins."""
        rows = [
            {"value": "348864", "status": "OK"},
            {"value": CROP_ID, "status": "OK"},
        ]
        assert [row["value"] for row in collapse_duplicate_crops(rows)] == [CROP_ID]

    def test_a_short_full_id_keeps_its_other_crop_out(self):
        """A shorter id that is not a prefix of the owner stays its own order."""
        rows = [
            {"value": "34199930808", "status": "OK"},
            {"value": "34886439691312", "status": "OK"},
            {"value": CROP_ID, "status": "OK"},
        ]
        assert [row["value"] for row in collapse_duplicate_crops(rows)] == [
            "34199930808",
            "34886439691312",
        ]

    def test_the_very_same_id_twice_is_one_row(self):
        """A re-sent screenshot is not a second order — and keeps its details."""
        first = {"value": FULL_ID, "status": "OK", "name": "", "address": "12 MG Road"}
        second = {"value": FULL_ID, "status": "OK", "name": "sachin", "address": ""}
        kept = collapse_duplicate_crops([first, second])
        assert [row["value"] for row in kept] == [FULL_ID]
        assert kept[0]["name"] == "sachin"
        assert kept[0]["address"] == "12 MG Road"

    def test_a_hash_prefixed_crop_collapses(self):
        """A Meesho ``#`` in front of the crop does not make it another order."""
        rows = [
            {"value": FULL_ID, "status": "OK"},
            {"value": "#" + CROP_ID, "status": "OK"},
        ]
        assert [row["value"] for row in collapse_duplicate_crops(rows)] == [FULL_ID]

    def test_a_name_row_never_anchors_a_collapse(self):
        """A fallback name carrying a phone number is not an id."""
        rows = [
            {"value": "Priya Sharma 7418622538", "status": "NAME"},
            {"value": CROP_ID, "status": "OK"},
        ]
        assert collapse_duplicate_crops(rows) == rows

    def test_an_address_row_never_anchors_a_collapse(self):
        """A fallback address carrying a PIN code is not an id either."""
        rows = [
            {"value": "12 MG Road, Pune 411001", "status": "ADDR"},
            {"value": CROP_ID, "status": "OK"},
        ]
        assert collapse_duplicate_crops(rows) == rows


# ---------------------------------------------------------------------------
# The exported master list agrees with the in-place fill
# ---------------------------------------------------------------------------
class TestExportAgreesWithTheFill:
    def test_master_list_value_uses_the_id_of_the_collapsed_chat(self):
        """The Export Notepad button must not write the name for this chat."""
        groups = [
            [
                {"order_id": FULL_ID, "name": "sachin", "address": "12 MG Road"},
                {"order_id": CROP_ID, "name": "", "address": ""},
            ]
        ]
        value, notice, kind = master_list_value(groups[0])
        assert value == FULL_ID
        assert notice == ""
        assert kind == ""

    def test_a_real_multi_order_chat_still_uses_the_name(self):
        """Two genuinely different orders keep the old multi-order rule."""
        rows = [
            {"order_id": "1111222233334444", "name": "Priya Sharma", "address": ""},
            {"order_id": "5555666677778888", "name": "Priya Sharma", "address": ""},
        ]
        value, notice, kind = master_list_value(rows)
        assert value == "Priya Sharma"
        assert notice == ""


# ---------------------------------------------------------------------------
# Chat 2446: the crop itself reached the band (18 digits + its 16-digit head)
# ---------------------------------------------------------------------------
CHAT_2446 = 2446
FULL_2446 = "354860076169629184"
CROP_2446 = FULL_2446[:16]  # "3548600761696291" - the back of the screen cut off

OCR_FULL_2446 = f"""ORDER DETAILS
Order ID #{FULL_2446}
Out for Delivery
"""

OCR_CROP_2446 = f"""ORDER DETAILS
Order ID #{CROP_2446}
Customer Name: Subhajit Panja
Delivery Address
chand chok(sonatala)
chand chok, West Bengal, 711412
Contact Number - 9876543210
"""


class TestACropThatReachesTheBand:
    """A 16-digit crop used to look like a full id, so it stayed a 2nd order."""

    def test_the_shared_rule_folds_a_16_digit_head_into_its_full_id(self):
        rows = [
            {"value": FULL_2446, "status": "OK", "name": "", "address": ""},
            {"value": CROP_2446, "status": "OK", "name": "Subhajit Panja",
             "address": "chand chok, West Bengal, 711412"},
        ]
        kept = collapse_duplicate_crops(rows)
        assert [row["value"] for row in kept] == [FULL_2446]
        assert kept[0]["name"] == "Subhajit Panja"
        assert kept[0]["address"] == "chand chok, West Bengal, 711412"

    def test_the_longer_id_wins_when_the_crop_is_listed_first(self):
        rows = [
            {"value": CROP_2446, "status": "OK"},
            {"value": FULL_2446, "status": "OK"},
        ]
        assert [
            row["value"] for row in collapse_duplicate_crops(rows)
        ] == [FULL_2446]

    @pytest.mark.parametrize("cut", [16, 17])
    def test_any_band_length_crop_folds(self, cut):
        rows = [
            {"value": FULL_2446, "status": "OK"},
            {"value": FULL_2446[:cut], "status": "OK"},
        ]
        assert [
            row["value"] for row in collapse_duplicate_crops(rows)
        ] == [FULL_2446]

    def test_two_ids_of_the_same_length_stay_two_orders(self):
        rows = [
            {"value": FULL_2446[:16], "status": "OK"},
            {"value": FULL_2446[:15] + "2", "status": "OK"},
        ]
        assert collapse_duplicate_crops(rows) == rows

    def test_the_chat_is_one_order_end_to_end(self, tmp_path):
        chat = {"id": "c1", "name": str(CHAT_2446)}
        api = FakeAPI(
            chats={str(CHAT_2446): chat},
            messages={"c1": [make_message("p1", image=True),
                             make_message("p2", image=True)]},
            media={"p1": OCR_FULL_2446.encode("utf-8"),
                   "p2": OCR_CROP_2446.encode("utf-8")},
        )
        list_path = tmp_path / "list.txt"
        notepad = NotepadWriter(str(list_path), mode="index")
        orch = build_orch(tmp_path, api, FakeOCR(), notepad)
        logs: list[str] = []
        orch.log_callback = logs.append

        summary = orch.run(CHAT_2446, CHAT_2446)
        result = summary.results[0]

        assert result.order_ids == [FULL_2446]
        assert CROP_2446 not in result.order_ids
        lines = [line.strip() for line in notepad._read_raw_lines()]
        assert lines[CHAT_2446 - 1] == FULL_2446
        assert not [line for line in logs if "MULTI" in line]

    def test_the_export_writes_the_id_not_a_name(self):
        rows = [
            {"order_id": FULL_2446, "name": "", "address": ""},
            {"order_id": CROP_2446, "name": "Subhajit Panja", "address": ""},
        ]
        value, notice, kind = master_list_value(rows)
        assert value == FULL_2446
        assert notice == ""
        assert kind == ""
