from __future__ import annotations

import os

from core.orchestrator import Orchestrator
from extractor.parser import extract_fields, extract_fields_multi
from extractor.rules import Rules
from output.writer import NotepadWriter
from state.state import StateStore
from tests.test_phase3 import FakeAPI, FakeOCR, make_message

CONFIG = {
    "whatsapp_api": {"provider": "waha", "base_url": "http://localhost:3000"},
    "extraction": {
        "order_id_labels": ["Order ID", "Order #"],
        "name_labels": ["Customer Name", "Name"],
        "address_labels": ["Address"],
        "order_id_truncate_length": 0,
        "order_id_truncate_from": "first",
        "multi_order_output": True,
        "truncated_id_min_digits": 6,
        "cropped_id_is_complete": True,
        "collect": "single",
        "min_unlabelled_id_digits": 16,
        "max_unlabelled_id_digits": 18,
        "list_page_max_candidates": 3,
        "require_order_id_label": True,
        "full_id_min_digits": 16,
        "max_labelled_id_digits": 18,
    },
    "ocr": {"upscale_factor": 1},
    "output": {"default_file": "orders.txt", "date_format": "%Y-%m-%d %H:%M:%S"},
    "processing": {"delay_between_chats": 0, "max_retries": 1, "retry_backoff": 0},
}

PAYMENT_TEXT = """Transaction Successful
08:45 PM on 07 Nov 2026
Paid to
VIPIn
+91 ••••••6755
Banking Name : Vipin
Transfer Details
PhonePe Transaction ID
T2611072028540388626228
UTR: 451568778588
"""


def test_payment_screenshot_returns_no_id_and_no_name():
    rules = Rules.from_config(CONFIG)
    for result in (
        extract_fields(PAYMENT_TEXT, "", rules),
        extract_fields_multi(PAYMENT_TEXT, "", rules),
    ):
        assert result["payment_screen"] is True
        assert result["reason"] == "payment screenshot is not an order"
        assert result["type"] == "FAILED"
        assert result["order_id"] == ""
        assert result["order_ids"] == []
        assert result["name"] == ""
        assert result["address"] == ""


def test_real_order_screen_is_not_flagged_as_payment():
    rules = Rules.from_config(CONFIG)
    result = extract_fields(
        """ORDER DETAILS
Order ID #342169589629518912
Customer Name: Priya
Delivery Address
12 MG Road, Pune 411001
""",
        "",
        rules,
    )
    assert result["payment_screen"] is False
    assert result["order_id"] == "342169589629518912"


def test_orchestrator_skips_payment_screens_without_writing_a_name(tmp_path):
    message = make_message("m1", image=True)
    message["media"] = {"mimetype": "image/jpeg"}
    api = FakeAPI(
        chats={"12988": {"id": "chat-12988", "name": "12988"}},
        messages={"chat-12988": [message]},
        media={"m1": b"payment"},
    )
    ocr = FakeOCR(texts={"m1.jpg": PAYMENT_TEXT})
    writer = NotepadWriter(str(tmp_path / "master.txt"), mode="index")
    orch = Orchestrator(
        api_client=api,
        ocr_engine=ocr,
        writer=writer,
        state=StateStore(str(tmp_path / "state.db")),
        rules=Rules.from_config(CONFIG),
        config=CONFIG,
        assets_dir=str(tmp_path / "assets"),
        logs_dir=str(tmp_path / "logs"),
        review_dir=str(tmp_path / "review"),
        notepad_writer=writer,
    )
    summary = orch.run(12988, 12988)
    assert orch.payment_images == 1
    assert summary.results[0].status in ("FAILED", "NO_IMAGE")
    assert os.path.isfile(str(tmp_path / "master.txt")) is False or all(
        "VIPIn" not in line and "Vipin" not in line
        for line in open(str(tmp_path / "master.txt"), encoding="utf-8")
    )
