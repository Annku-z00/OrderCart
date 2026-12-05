"""The Merge old list feature.

A seller uploads an old Notepad list in the same positional format the app
writes (line N = internal chat N, value only), scopes which of our extracted
order IDs to add (dates / all / chat-id range), and exports one merged list.
Duplicate raw numbers must be warned about *before* anything is written.
"""
from __future__ import annotations

import os

import pytest

import main_web


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    instance = main_web.Api()
    out = os.path.join(str(tmp_path), "orders.csv")
    with open(out, "w", encoding="utf-8", newline="") as fh:
        fh.write(
            "internal_id,order_id,name,address,status,source,confidence,"
            "partial,timestamp\n"
        )
        fh.write("3,342222,radha,city,OK,image,0.9,false,2026-10-21 12:00:00\n")
        fh.write("5,342333,meera,city,OK,image,0.9,false,2026-10-22 12:00:00\n")
    instance.config.setdefault("output", {})
    instance.config["output"]["default_file"] = out
    return instance


def test_positional_upload_merges_with_all_data(api):
    # line 1 = chat 1, line 7 = chat 7; our data fills chats 3 and 5.
    old = "OLD1\n\n\n\n\n\nOLD7\n"
    result = api.preview_merge(old, [main_web.ALL_DATES], "order")

    assert result["ok"] is True
    assert result["uploaded_count"] == 2
    assert result["our_count"] == 2
    assert result["merged_count"] == 4
    assert result["conflicts"] == []
    assert result["warnings"] == []
    assert result["total_lines"] == 7
    assert result["breakdown"] == {
        "old_only": 2, "app_only": 2, "same_value": 0, "conflicts": 0,
    }
    assert result["preview"] == [
        {"line": 1, "value": "OLD1"},
        {"line": 3, "value": "342222"},
        {"line": 5, "value": "342333"},
        {"line": 7, "value": "OLD7"},
    ]


def test_a_conflict_is_reported_and_blocks_export_until_confirmed(api):
    old = "OLD1\n\nOLD3\n"  # chat 3 already has a different value
    check = api.preview_merge(old, [main_web.ALL_DATES], "order")

    assert check["conflicts"] == [{
        "internal_id": "3", "old": "OLD3", "new": "342222",
    }]
    blocked = api.export_merge(old, [main_web.ALL_DATES], "order")
    assert blocked["ok"] is False
    assert blocked["needs_confirmation"] is True

    allowed = api.export_merge(
        old, [main_web.ALL_DATES], "order", allow_conflicts=True
    )
    assert allowed["ok"] is True
    with open(allowed["path"], encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    assert lines[2] == "342222"  # freshly extracted data wins


def test_duplicate_raw_number_in_uploaded_file_warns(api):
    old = "3\tAAA\n3\tBBB\n7\tCCC\n"
    result = api.preview_merge(old, [], "order")

    assert any("Duplicate raw number 3" in w for w in result["warnings"])
    assert result["uploaded_count"] == 2
    # Our extracted value still wins for chat 3; the duplicate only warns.
    preview = {item["line"]: item["value"] for item in result["preview"]}
    assert preview[3] == "342222"
    assert preview[7] == "CCC"


def test_chat_id_range_narrows_our_side(api):
    old = "OLD1\n"  # only the old file supplies chat 1
    result = api.preview_merge(old, [main_web.ALL_DATES], "order", ["5", None])

    values = {item["line"]: item["value"] for item in result["preview"]}
    assert values.get(1) == "OLD1"
    assert values.get(3) is None      # chat 3 outside the range
    assert values.get(5) == "342333"  # chat 5 inside the range
