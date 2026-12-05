"""Regression tests for recently fixed Order-row / export behaviours.

These cover fixes in ``main_web.py``:

* ``save_order_row`` follows the status transitions the older editor used
  (``FAILED`` -> ``FALLBACK_NAME`` / ``FALLBACK_ADDRESS`` / ``OK``);
* a pasted address keeps its newlines out of the one-line output file;
* an unchanged re-save is a no-op (``changed == 0`` and no file rewrite);
* the seller's Notepad list is kept in step with a corrected order id;
* ``_update_row_fields`` rewrites *every* duplicate scan of a row;
* ``_selected_notepad_rows`` dates a chat by its latest scan and applies the
  SQLite row-edit overlay;
* the export pipeline decodes ``TRUNC:`` in the plain ``id,value`` format;
* ``_merge_app_values`` resolves a multi-order chat to the customer's name.

Everything runs offline against ``tmp_path`` output files.
"""

from __future__ import annotations

import csv
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import main_web  # noqa: E402  (ROOT must be on sys.path first)
from state.state import StateStore  # noqa: E402

HEADER = (
    "internal_id,order_id,name,address,status,source,confidence,"
    "partial,timestamp\n"
)


def _write(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(HEADER)
        for row in rows:
            fh.write(row + "\n")


def _rows(path):
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _api(tmp_path, monkeypatch, rows):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    out = os.path.join(str(tmp_path), "orders.csv")
    _write(out, rows)
    api.config.setdefault("output", {})
    api.config["output"]["default_file"] = out
    api.config["output"]["notepad_file"] = ""
    return api, out


FAILED = "16768,,,,FAILED,image,0,false,2026-11-03 12:00:00"
SINGLE = (
    "16766,348657886798916800,priya,pune 411001,OK,image,0.9,false,"
    "2026-11-03 12:00:00"
)


def _key(api):
    return api.get_orders()[0]["row_key"]


class TestSaveOrderRowStatusTransitions:
    """A FAILED row moves to the status that matches the data just saved."""

    def test_saving_a_name_marks_the_row_fallback_name(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [FAILED])
        key = _key(api)

        result = api.save_order_row(key, {"name": "Priya Sharma"})

        assert result["ok"] is True, result
        saved = api._saved_order_rows()[key]
        assert saved["name"] == "Priya Sharma"
        assert saved["status"] == "FALLBACK_NAME"
        csv_row = _rows(out)[0]
        assert csv_row["name"] == "Priya Sharma"
        assert csv_row["status"] == "FALLBACK_NAME"

    def test_saving_an_address_marks_the_row_fallback_address(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [FAILED])
        key = _key(api)

        result = api.save_order_row(key, {"address": "12 MG Road"})

        assert result["ok"] is True, result
        saved = api._saved_order_rows()[key]
        assert saved["address"] == "12 MG Road"
        assert saved["status"] == "FALLBACK_ADDRESS"
        assert _rows(out)[0]["status"] == "FALLBACK_ADDRESS"

    def test_saving_an_order_id_marks_the_row_ok(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [FAILED])
        key = _key(api)

        result = api.save_order_row(key, {"order_id": "3420026566347011"})

        assert result["ok"] is True, result
        saved = api._saved_order_rows()[key]
        assert saved["order_id"] == "3420026566347011"
        assert saved["status"] == "OK"
        csv_row = _rows(out)[0]
        assert csv_row["order_id"] == "3420026566347011"
        assert csv_row["status"] == "OK"


class TestAddressNewlineNormalisation:
    def test_a_pasted_multiline_address_is_stored_on_one_line(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [FAILED])
        key = _key(api)

        result = api.save_order_row(
            key, {"address": "12 MG Road\nPune 411001"}
        )

        assert result["ok"] is True, result
        expected = "12 MG Road|Pune 411001"
        assert api._saved_order_rows()[key]["address"] == expected
        csv_address = _rows(out)[0]["address"]
        assert csv_address == expected
        assert "\n" not in csv_address


class TestDiffBasedChangedCount:
    def test_resaving_unchanged_values_changes_nothing(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        key = _key(api)
        with open(out, "rb") as fh:
            before = fh.read()

        result = api.save_order_row(key, {
            "order_id": "348657886798916800",
            "name": "priya",
            "address": "pune 411001",
        })

        assert result["ok"] is True, result
        assert result["changed"] == 0
        assert result["fields"] == []
        with open(out, "rb") as fh:
            assert fh.read() == before
        assert api._saved_order_rows() == {}


class TestNotepadSync:
    def test_a_corrected_id_updates_the_plain_notepad_list(
        self, tmp_path, monkeypatch
    ):
        api, _ = _api(tmp_path, monkeypatch, [FAILED])
        key = _key(api)
        notepad_path = os.path.join(str(tmp_path), "master.txt")
        with open(notepad_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("16768,FAILED\n")
        api.config["output"]["notepad_file"] = notepad_path
        api.config["output"]["notepad_mode"] = "append"

        result = api.save_order_row(key, {"order_id": "3420026566347011"})

        assert result["ok"] is True, result
        with open(notepad_path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        assert lines == ["16768,3420026566347011"]


class TestUpdateRowFieldsDuplicates:
    def test_every_duplicate_scan_of_a_row_is_updated(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [
            "16766,348657886798916800,priya,pune,OK,image,0.9,false,"
            "2026-11-03 12:00:00",
            "16766,348657886798916800,priya,pune,OK,image,0.9,false,"
            "2026-11-03 13:00:00",
        ])

        changed = main_web.Api._update_row_fields(
            out, "16766", "348657886798916800", "OK", {"name": "Fixed"}
        )

        assert changed == 2
        assert [row["name"] for row in _rows(out)] == ["Fixed", "Fixed"]


class TestSelectedNotepadRowsLastScanScope:
    def test_a_rescanned_chat_leaves_the_older_date(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [
            "16767,341873202440000001,priya,pune,OK,image,0.9,false,"
            "2026-11-04 09:00:00",
        ])
        store = StateStore(api._order_edits_path())
        try:
            store.mark_processed(
                16767, {"status": "OK"}, timestamp="2026-11-05 08:00:00"
            )
        finally:
            store.close()

        older = api._selected_notepad_rows(["2026-11-04"], "last")
        assert all(not group for group in older.values())

        newer = api._selected_notepad_rows(["2026-11-05"], "last")
        ids = [row["internal_id"] for row in newer["2026-11-05"]]
        assert "16767" in ids


class TestSelectedNotepadRowsEditOverlay:
    def test_a_saved_name_shows_in_the_export_rows(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [FAILED])
        key = _key(api)
        assert api.save_order_row(key, {"name": "Priya Sharma"})["ok"] is True

        rows = api._selected_notepad_rows(["2026-11-03"], "order")["2026-11-03"]

        assert len(rows) == 1
        assert rows[0]["name"] == "Priya Sharma"
        assert rows[0]["status"] == "FALLBACK_NAME"


class TestTxtTruncDecoding:
    def test_trunc_prefix_is_decoded_not_treated_as_ok(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [])
        txt_path = os.path.join(str(tmp_path), "orders.txt")
        with open(txt_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("12988,TRUNC:34187320244\n12990,FAILED\n")
        api.config["output"]["default_file"] = txt_path

        rows = api._selected_notepad_rows(
            [main_web.ALL_DATES], "order"
        )[main_web.ALL_DATES]

        trunc_row = next(row for row in rows if row["internal_id"] == "12988")
        assert trunc_row["status"] == "TRUNC"
        assert trunc_row["order_id"].startswith("TRUNC:")
        assert trunc_row["status"] != "OK"


class TestMergeAppValuesMultiOrder:
    def test_a_multi_order_chat_resolves_to_the_customer_name(
        self, tmp_path, monkeypatch
    ):
        api, _ = _api(tmp_path, monkeypatch, [
            "12988,341873202440000001,Priya Sharma,addr1,OK,image,0.9,false,"
            "2026-11-03 12:00:00",
            "12988,341873202440000002,Priya Sharma,addr2,OK,image,0.9,false,"
            "2026-11-03 12:00:00",
        ])

        values = api._merge_app_values([main_web.ALL_DATES], "order")

        assert values["12988"] == "Priya Sharma"


class TestRefusedEdits:
    """Edits that would lose real data are refused before anything is saved."""

    def test_clearing_a_real_order_id_is_refused(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        key = _key(api)

        result = api.save_order_row(key, {"order_id": ""})

        assert result["ok"] is False, result
        assert "cannot be empty" in result["error"]
        assert _rows(out)[0]["order_id"] == "348657886798916800"
        assert api._saved_order_rows() == {}

    def test_a_plain_file_refuses_a_name_next_to_an_order_id(
        self, tmp_path, monkeypatch
    ):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])
        txt_path = os.path.join(str(tmp_path), "orders.txt")
        with open(txt_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("16766,348657886798916800\n")
        api.config["output"]["default_file"] = txt_path
        with open(txt_path, "rb") as fh:
            before = fh.read()

        result = api.save_order_row(_key(api), {"name": "Priya Sharma"})

        assert result["ok"] is False, result
        assert "one value per chat" in result["error"]
        with open(txt_path, "rb") as fh:
            assert fh.read() == before
        assert api._saved_order_rows() == {}


class TestSameDayReprocess:
    def test_same_day_reprocess_uses_the_corrected_order_id(
        self, tmp_path, monkeypatch
    ):
        api, _ = _api(tmp_path, monkeypatch, [
            "16766,348657886798916800,Priya Sharma,addr1,OK,image,0.9,false,"
            "2026-11-03 12:00:00",
            "16766,3420026566347011,Priya Sharma,addr2,OK,image,0.9,false,"
            "2026-11-03 13:00:00",
        ])

        rows = api._selected_notepad_rows(["2026-11-03"], "order")["2026-11-03"]

        # Both scans are on the same date; the exact-latest-scan collapse keeps
        # only the 13:00 reprocess, so the corrected id survives (it is NOT
        # collapsed into the multi-order "Priya Sharma" name).
        assert len(rows) == 1
        assert rows[0]["order_id"] == "3420026566347011"
        assert api._merge_app_values(["2026-11-03"], "order")["16766"] == (
            "3420026566347011"
        )


class TestStatusOnlyFieldWrite:
    def test_status_only_write_updates_every_duplicate(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [
            "16766,348657886798916800,priya,pune,OK,image,0.9,false,"
            "2026-11-03 12:00:00",
            "16766,348657886798916800,priya,pune,OK,image,0.9,false,"
            "2026-11-03 13:00:00",
        ])

        changed = main_web.Api._update_row_fields(
            out, "16766", "348657886798916800", "OK", {}, "FALLBACK_NAME"
        )

        assert changed == 2
        assert [row["status"] for row in _rows(out)] == [
            "FALLBACK_NAME", "FALLBACK_NAME"
        ]


class TestExplicitStatusUppercase:
    def test_explicit_lowercase_status_is_uppercased(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [FAILED])
        key = _key(api)

        result = api.save_order_row(
            key, {"name": "Priya Sharma", "status": "failed"}
        )

        assert result["ok"] is True, result
        assert api._saved_order_rows()[key]["status"] == "FALLBACK_NAME"
        assert _rows(out)[0]["status"] == "FALLBACK_NAME"


class TestWriteResultTimestamp:
    def test_one_write_stamps_every_order_row_identically(
        self, tmp_path, monkeypatch
    ):
        from output.csv_writer import CSVWriter

        api, out = _api(tmp_path, monkeypatch, [])
        writer = CSVWriter(str(out))
        writer.write_result(12988, {
            "type": "OK",
            "order_rows": [{"value": "111111"}, {"value": "222222"}],
        })

        rows = _rows(out)
        assert len(rows) == 2
        assert len({row["timestamp"] for row in rows}) == 1


def test_csv_correction_preserves_the_scan_timestamp(tmp_path, monkeypatch):
    from output.csv_writer import CSVWriter

    out = os.path.join(str(tmp_path), "orders.csv")
    writer = CSVWriter(out)
    writer.write_result(16766, {
        "type": "OK",
        "order_rows": [{"value": "111111"}, {"value": "222222"}],
    })
    before = {row["order_id"]: row["timestamp"] for row in _rows(out)}
    assert len(set(before.values())) == 1

    changed = writer.apply_corrections(
        {16766: "3420026566347011"},
        status="OK", source="manual", matches={16766: "111111"},
    )
    assert changed == 1
    after = _rows(out)
    assert {row["order_id"] for row in after} == {"3420026566347011", "222222"}
    assert all(
        row["timestamp"] == next(iter(before.values())) for row in after
    )
