"""
tests/test_order_row_edit.py
============================

Direct, unrestricted editing of the Orders table by **row ID**.

The old editors refused a row because it was a collapsed MULTI chat, had no
Order ID, or carried a value that did not look like a Meesho id.  Every row is
now editable: pencil + click targets are always rendered, no client-side field
rule blocks a draft, and the bridge saves by ``row_key`` (the primary key of
``order_rows`` in ``state.db``) rather than guessing from ``order_id``.

What must hold:

* an edit writes that exact SQLite record with ``edited_by_user = 1`` and an
  ``updated_at`` timestamp, and the refreshed ``get_orders()`` shows it;
* a blank Order ID, a MULTI row and a row with only a name save without a
  "cannot edit" message;
* a reprocess that appends a newer scan underneath cannot take the value back;
* repeated edits update one row, not a chain of overrides;
* a real DB failure is surfaced as an error, not a debug-only message;
* deleting the row removes its saved record too.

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


SINGLE = "16766,348657886798916800,priya,pune 411001,OK,image,0.9,false," \
         "2026-11-03 12:00:00"
BLANK = "16768,,Priya Sharma,12 MG Road,OK,image,0.9,false,2026-11-03 12:00:00"
TWO = [
    # Same scan timestamp => both rows survive the "latest scan" collapse, then
    # the two distinct ids make a MULTI row in the table.
    "16770,348657886798916800,priya,pune 411001,OK,image,0.9,false,"
    "2026-11-03 12:00:00",
    "16770,348676956765407104,ravi,delhi 110001,OK,image,0.9,false,"
    "2026-11-03 12:00:00",
]


def _row(api, key):
    return next(
        row for row in api.get_orders()
        if str(row.get("row_key") or "") == key
    )


class TestRowKeyedSave:
    def test_every_displayed_row_has_a_stable_primary_key(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE, BLANK])

        first = api.get_orders()
        second = api.get_orders()

        keys = [row["row_key"] for row in first]
        assert keys == [row["row_key"] for row in second]
        assert len(set(keys)) == len(keys)
        assert any(row["order_id"] == "" for row in first)

    def test_a_blank_order_id_row_saves_by_key(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [BLANK])
        key = api.get_orders()[0]["row_key"]

        result = api.save_order_row(key, {"order_id": "3420026566347011"})

        assert result["ok"] is True, result
        assert result["changed"] == 1
        assert _row(api, key)["order_id"] == "3420026566347011"
        assert _rows(out)[0]["order_id"] == "3420026566347011"

    def test_any_text_is_accepted_as_a_value(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])
        key = api.get_orders()[0]["row_key"]

        result = api.save_order_row(key, {
            "order_id": "not-a-number",
            "name": "A very long name with spaces & punctuation — ok",
            "address": "",
        })

        assert result["ok"] is True, result
        row = _row(api, key)
        assert row["order_id"] == "not-a-number"
        assert row["name"].startswith("A very long name")
        assert row["address"] == ""

    def test_a_multi_order_row_saves_without_touching_the_ambiguous_file(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, TWO)
        key = api.get_orders()[0]["row_key"]
        before = _rows(out)

        result = api.save_order_row(key, {"name": "Corrected Customer"})

        assert result["ok"] is True, result
        assert _row(api, key)["name"] == "Corrected Customer"
        # One row of a collapsed chat cannot be pinned in the file; the SQLite
        # record is authoritative and the file is left exactly as it was.
        assert _rows(out) == before

    def test_a_same_name_multi_row_also_leaves_the_file_alone(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [
            "16771,111111,same name,pune,OK,image,0.9,false,2026-11-03 12:00:00",
            "16771,222222,same name,delhi,OK,image,0.9,false,2026-11-03 12:00:00",
        ])
        key = api.get_orders()[0]["row_key"]
        before = _rows(out)

        result = api.save_order_row(key, {"order_id": "333333"})

        assert result["ok"] is True, result
        assert _row(api, key)["order_id"] == "333333"
        assert _rows(out) == before

    def test_a_reprocess_cannot_take_the_value_back(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        key = api.get_orders()[0]["row_key"]
        assert api.save_order_row(key, {"order_id": "999999"})["ok"] is True

        with open(out, "a", encoding="utf-8", newline="") as fh:
            fh.write(
                "16766,348657886798916800,priya,pune 411001,OK,image,0.9,false,"
                "2026-12-01 09:00:00\n"
            )

        row = _row(api, key)
        assert row["order_id"] == "999999"
        assert row["edited_by_user"] is True

    def test_repeated_edits_update_one_sqlite_row(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])
        key = api.get_orders()[0]["row_key"]

        for value in ("111111", "222222", "333333"):
            assert api.save_order_row(key, {"order_id": value})["ok"] is True

        saved = api._saved_order_rows()
        assert list(saved) == [key]
        assert saved[key]["order_id"] == "333333"
        assert saved[key]["edited_by_user"] is True
        assert saved[key]["updated_at"]

    def test_a_db_failure_is_a_visible_error(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        key = api.get_orders()[0]["row_key"]

        def boom(record):
            raise main_web.OrderStoreError("database is locked")

        monkeypatch.setattr(api, "_write_order_row_record", boom)

        result = api.save_order_row(key, {"name": "Should not be saved"})

        assert result["ok"] is False
        assert "orders database" in result["error"]
        assert "locked" in result["error"]
        assert _rows(out)[0]["name"] == "priya"

    def test_a_missing_row_id_is_a_clear_error(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])

        result = api.save_order_row("", {"name": "x"})

        assert result["ok"] is False
        assert "row id" in result["error"]

    def test_a_run_in_progress_blocks_the_save(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        key = api.get_orders()[0]["row_key"]
        api._running.set()

        result = api.save_order_row(key, {"name": "x"})

        assert result["ok"] is False
        assert "run is in progress" in result["error"]
        assert _rows(out)[0]["name"] == "priya"

    def test_deleting_the_row_removes_its_saved_record(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])
        key = api.get_orders()[0]["row_key"]
        assert api.save_order_row(key, {"name": "Priya Sharma"})["ok"] is True

        result = api.delete_order("16766", "348657886798916800", "OK")

        assert result["ok"] is True, result
        assert api._saved_order_rows() == {}
        assert result["orders"] == []


class TestUnrestrictedEditUi:
    """The pencil and click targets exist on every row, MULTI or empty."""

    def _js(self):
        return open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8").read()

    def test_no_multi_order_guard_is_left_in_the_ui(self):
        js = self._js()
        assert "isMultiOrderRow" not in js
        assert "correct them in the output file" not in js
        actions = js.split("function makeActionsCell(tr) {", 1)[1]
        actions = actions.split("\n}", 1)[0]
        assert "btn.disabled = true" not in actions

    def test_all_three_editors_save_by_row_key(self):
        js = self._js()
        assert js.count("a.save_order_row(rowKey") == 3
        assert "tr.dataset.rowKey = String(row.row_key || \"\").trim();" in js
        assert "a.apply_correction(" not in js
        assert "a.apply_order_edit(" not in js

    def test_order_id_and_field_pencils_are_always_appended(self):
        js = self._js()
        order_cell = js.split("function fillOrderCell(td, tr) {", 1)[1]
        order_cell = order_cell.split("\n}", 1)[0]
        assert "if (isMultiOrderRow(tr)) return;" not in order_cell
        assert "isMultiOrderRow" not in order_cell
        assert "editBtn.addEventListener(\"click\", () => startRowEdit(tr));" in order_cell
        field_cell = js.split("function fillFieldCell(field, tr) {", 1)[1]
        field_cell = field_cell.split("\n}", 1)[0]
        # The only return is the normal one at the end — no early guard.
        assert field_cell.count("return td;") == 1
        assert "editBtn.addEventListener(\"click\", () => startFieldEdit(tr, field));" in field_cell

    def test_blank_values_are_not_blocked(self):
        js = self._js()
        assert "Enter an order id before saving." not in js
        assert "An order id cannot be empty" not in js
        assert "digits only" not in js
        assert "characters max" not in js
        save = js.split("async function saveRowEdit()", 1)[1]
        assert "a.save_order_row(rowKey, { order_id: value })" in save

    def test_the_row_editor_never_refuses_a_draft(self):
        js = self._js()
        validate = js.split("function validateRowDraft(draft, original) {", 1)[1]
        assert validate.split("\n}", 1)[0].strip() == 'return "";'
        field = js.split("function fieldDraftError(field, draft) {", 1)[1]
        assert 'return "";' in field.split("\n}", 1)[0]

    def test_a_refresh_keeps_an_open_editor_on_its_row_key(self):
        js = self._js()
        capture = js.split("function captureOpenEditor()", 1)[1]
        assert "rowKey: tr.dataset.rowKey || \"\"" in capture
        restore = js.split("function restoreOpenEditor(draft) {", 1)[1]
        assert "(row.dataset.rowKey || \"\") === draft.rowKey" in restore
