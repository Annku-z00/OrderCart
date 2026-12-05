"""
tests/test_order_delete.py
==========================

Orders → **Delete**: the seller selects one row in the Orders table and the
row goes away, after the UI asked twice.

What must hold:

* only the selected row disappears — the rest of the table survives, header
  and columns intact;
* one internal id can carry several orders, so the ``order_id`` pins the
  deletion to the exact row the seller was looking at;
* a delete never happens while a run is active;
* a row that is not in the file is reported, not silently "deleted".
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
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    out = os.path.join(str(tmp_path), "orders.csv")
    _write(out, rows)
    api.config.setdefault("output", {})
    api.config["output"]["default_file"] = out
    return api, out


class TestDeleteOrder:
    def test_the_selected_row_is_the_only_one_that_goes(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            [
                "16766,348657886798916800,priya,pune 411001,OK,image,0.9,false,"
                "2026-11-03 12:00:00",
                "16767,348676956765407104,ravi,delhi 110001,OK,image,0.9,false,"
                "2026-11-03 12:01:00",
                "16768,348537632420348,sachin,mumbai 400001,OK,image,0.9,false,"
                "2026-11-03 12:02:00",
            ],
        )

        result = api.delete_order("16767", "348676956765407104")

        assert result["ok"] is True
        assert result["deleted"] == 1
        left = _rows(out)
        assert [row["internal_id"] for row in left] == ["16766", "16768"]
        # The header survived — the file is still a readable CSV.
        assert list(left[0].keys())[0] == "internal_id"
        assert len(result["orders"]) == 2

    def test_the_order_id_pins_the_row_of_a_multi_order_chat(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(
            tmp_path,
            monkeypatch,
            [
                "16770,348657886798916800,priya,pune 411001,OK,image,0.9,false,"
                "2026-11-03 12:00:00",
                "16770,348676956765407104,ravi,delhi 110001,OK,image,0.9,false,"
                "2026-11-03 12:00:30",
            ],
        )

        assert api.delete_order("16770", "348676956765407104")["ok"] is True

        left = _rows(out)
        assert len(left) == 1
        assert left[0]["order_id"] == "348657886798916800"

    def test_an_unknown_row_is_reported_and_the_file_is_untouched(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(
            tmp_path,
            monkeypatch,
            ["16766,348657886798916800,priya,pune,OK,image,0.9,false,"
             "2026-11-03 12:00:00"],
        )
        before = open(out, encoding="utf-8").read()

        result = api.delete_order("99999", "123")

        assert result["ok"] is False
        assert "not in the output file" in result["error"]
        assert open(out, encoding="utf-8").read() == before

    def test_a_run_in_progress_blocks_the_delete(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            ["16766,348657886798916800,priya,pune,OK,image,0.9,false,"
             "2026-11-03 12:00:00"],
        )
        api._running.set()

        result = api.delete_order("16766", "348657886798916800")

        assert result["ok"] is False
        assert "run is in progress" in result["error"]
        assert len(_rows(out)) == 1

    def test_no_selection_is_a_clear_error(self, tmp_path, monkeypatch):
        api, _out = _api(tmp_path, monkeypatch, [])

        result = api.delete_order("", "")

        assert result["ok"] is False
        assert result["error"] == "no row selected"

    def test_a_missing_output_file_is_a_clear_error(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            ["16766,348657886798916800,priya,pune,OK,image,0.9,false,"
             "2026-11-03 12:00:00"],
        )
        os.remove(out)

        result = api.delete_order("16766", "348657886798916800")

        assert result["ok"] is False
        assert "does not exist" in result["error"]

    def test_a_comma_in_the_address_survives_the_rewrite(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            [
                '16766,348657886798916800,priya,"12 MG Road, Pune 411001",OK,'
                "image,0.9,false,2026-11-03 12:00:00",
                "16767,348676956765407104,ravi,delhi,OK,image,0.9,false,"
                "2026-11-03 12:01:00",
            ],
        )

        assert api.delete_order("16767", "348676956765407104")["ok"] is True

        left = _rows(out)
        assert left[0]["address"] == "12 MG Road, Pune 411001"

    def test_a_plain_notepad_output_is_filtered_line_by_line(
        self, tmp_path, monkeypatch
    ):
        api, _csv = _api(tmp_path, monkeypatch, [])
        plain = os.path.join(str(tmp_path), "list.txt")
        with open(plain, "w", encoding="utf-8") as fh:
            fh.write("16766,348657886798916800\n16767,348676956765407104\n")
        api.config["output"]["default_file"] = plain

        result = api.delete_order("16767", "348676956765407104")

        assert result["ok"] is True
        assert open(plain, encoding="utf-8").read() == "16766,348657886798916800\n"

    def test_the_delete_is_logged_for_the_audit_trail(
        self, tmp_path, monkeypatch, caplog
    ):
        api, out = _api(
            tmp_path,
            monkeypatch,
            ["16766,348657886798916800,priya,pune,OK,image,0.9,false,"
             "2026-11-03 12:00:00"],
        )

        with caplog.at_level("INFO", logger="ordercart"):
            api.delete_order("16766", "348657886798916800")

        text = caplog.text
        assert "event=order_deleted" in text
        assert "internal_id=16766" in text
        assert "source=ui" in text


class TestDeleteOrdersBulk:
    """Several ticked rows go in one rewrite — ``Api.delete_orders``."""

    def test_only_the_ticked_rows_disappear(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            [
                "16766,348657886798916800,priya,pune,OK,image,0.9,false,"
                "2026-11-03 12:00:00",
                "16767,348676956765407104,ravi,delhi,OK,image,0.9,false,"
                "2026-11-03 12:01:00",
                "16768,348537632420348,sachin,mumbai,OK,image,0.9,false,"
                "2026-11-03 12:02:00",
                "16769,348537632420349,anita,goa,OK,image,0.9,false,"
                "2026-11-03 12:03:00",
            ],
        )

        result = api.delete_orders([
            {"internal_id": "16767", "order_id": "348676956765407104"},
            {"internal_id": "16769", "order_id": "348537632420349"},
        ])

        assert result["ok"] is True
        assert result["deleted"] == 2
        assert result["pairs"] == 2
        left = _rows(out)
        assert [row["internal_id"] for row in left] == ["16766", "16768"]
        assert len(result["orders"]) == 2

    def test_pairs_are_accepted_as_tuples_too(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            [
                "16766,348657886798916800,priya,pune,OK,image,0.9,false,"
                "2026-11-03 12:00:00",
                "16767,348676956765407104,ravi,delhi,OK,image,0.9,false,"
                "2026-11-03 12:01:00",
            ],
        )

        assert api.delete_orders([("16766", "348657886798916800")])["ok"] is True
        assert [row["internal_id"] for row in _rows(out)] == ["16767"]

    def test_the_ui_camel_case_payload_is_accepted(self, tmp_path, monkeypatch):
        """Regression: the Orders view sends its row state as camelCase.

        ``delete_orders`` only compared ``internal_id`` / ``order_id``, found
        no pairs and answered "no rows selected" — so ticking two or more rows
        and pressing Delete deleted nothing at all (one row worked, because
        that path passes positional arguments).
        """
        api, out = _api(
            tmp_path,
            monkeypatch,
            [
                "16766,348657886798916800,priya,pune,OK,image,0.9,false,"
                "2026-11-03 12:00:00",
                "16767,348676956765407104,ravi,delhi,OK,image,0.9,false,"
                "2026-11-03 12:01:00",
            ],
        )

        result = api.delete_orders([
            {"internalId": "16766", "orderId": "348657886798916800"},
        ])

        assert result["ok"] is True
        assert result["deleted"] == 1
        assert [row["internal_id"] for row in _rows(out)] == ["16767"]

    def test_an_empty_selection_is_a_clear_error(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            ["16766,348657886798916800,priya,pune,OK,image,0.9,false,"
             "2026-11-03 12:00:00"],
        )
        before = open(out, encoding="utf-8").read()

        result = api.delete_orders([])

        assert result["ok"] is False
        assert result["error"] == "no rows selected"
        assert open(out, encoding="utf-8").read() == before

    def test_unknown_rows_are_reported_and_nothing_is_lost(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            ["16766,348657886798916800,priya,pune,OK,image,0.9,false,"
             "2026-11-03 12:00:00"],
        )
        before = open(out, encoding="utf-8").read()

        result = api.delete_orders([{"internal_id": "99999", "order_id": "1"}])

        assert result["ok"] is False
        assert "not in the output file" in result["error"]
        assert open(out, encoding="utf-8").read() == before

    def test_a_run_in_progress_blocks_the_bulk_delete(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path,
            monkeypatch,
            ["16766,348657886798916800,priya,pune,OK,image,0.9,false,"
             "2026-11-03 12:00:00"],
        )
        api._running.set()

        result = api.delete_orders([{"internal_id": "16766", "order_id": "348657886798916800"}])

        assert result["ok"] is False
        assert "run is in progress" in result["error"]
        assert len(_rows(out)) == 1

    def test_the_bulk_delete_is_logged_for_the_audit_trail(
        self, tmp_path, monkeypatch, caplog
    ):
        api, _out = _api(
            tmp_path,
            monkeypatch,
            ["16766,348657886798916800,priya,pune,OK,image,0.9,false,"
             "2026-11-03 12:00:00"],
        )

        with caplog.at_level("INFO", logger="ordercart"):
            api.delete_orders([{"internal_id": "16766", "order_id": "348657886798916800"}])

        text = caplog.text
        assert "event=orders_deleted" in text
        assert "source=ui" in text


class TestDeletePinsRowsWithoutAnOrderId:
    """A row with no order id is pinned by its status, not by the chat.

    Chat 1935 is the case: the stale ``FAILED`` row (the customer's two
    pictures are photos to be framed, not order screens) sat next to the row
    with the id the seller typed.  Ticking the ``FAILED`` row and pressing
    Delete used to remove **every** row of internal id 1935 — the extracted
    order id went with it.  The UI now sends the row's status, so only that
    kind of row goes.
    """

    FAILED = "1935,,,,FAILED,text,0.0,false,2026-11-16 15:15:20"
    ORDER = "1935,353580116087865920,,,OK,text,0.8,false,2026-11-16 15:32:36"
    NAME = "1935,,Priya,,FALLBACK_NAME,image,0.7,false,2026-11-16 15:40:00"

    def test_deleting_the_failed_row_keeps_the_extracted_order(self, tmp_path,
                                                              monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [self.FAILED, self.ORDER])

        result = api.delete_order("1935", "", "FAILED")

        assert result["ok"] is True
        left = _rows(out)
        assert [row["order_id"] for row in left] == ["353580116087865920"]

    def test_the_bulk_call_keeps_the_extracted_order_too(self, tmp_path,
                                                        monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [self.FAILED, self.ORDER])

        result = api.delete_orders([
            {"internalId": "1935", "orderId": "", "status": "FAILED"},
        ])

        assert result["ok"] is True
        assert [row["order_id"] for row in _rows(out)] == [
            "353580116087865920"
        ]

    def test_a_name_fallback_row_keeps_the_extracted_order(self, tmp_path,
                                                           monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [self.NAME, self.ORDER])

        result = api.delete_order("1935", "", "FALLBACK_NAME")

        assert result["ok"] is True
        assert [row["status"] for row in _rows(out)] == ["OK"]

    def test_without_a_status_every_row_of_the_chat_still_goes(self, tmp_path,
                                                              monkeypatch):
        """The documented ``order_id=""`` API keeps meaning "all rows"."""
        api, out = _api(tmp_path, monkeypatch, [self.FAILED, self.ORDER])

        result = api.delete_order("1935", "")

        assert result["ok"] is True
        assert _rows(out) == []

    def test_a_failed_row_that_is_not_in_the_file_is_reported(self, tmp_path,
                                                              monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [self.ORDER])

        result = api.delete_order("1935", "", "FAILED")

        assert result["ok"] is False
        assert "not in the output file" in result["error"]
        assert [row["order_id"] for row in _rows(out)] == [
            "353580116087865920"
        ]

    def test_the_plain_id_value_list_gets_the_same_treatment(self, tmp_path,
                                                             monkeypatch):
        """``orders.txt`` carries ``id,value`` — the status is decoded there."""
        import main_web

        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        out = os.path.join(str(tmp_path), "orders.txt")
        with open(out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("1935,FAILED\n1935,353580116087865920\n")
        api.config.setdefault("output", {})["default_file"] = out

        result = api.delete_order("1935", "", "FAILED")

        assert result["ok"] is True
        with open(out, encoding="utf-8") as fh:
            assert fh.read().splitlines() == ["1935,353580116087865920"]


class TestDeleteButtonInTheUi:
    """The button exists, is disabled until a row is selected, and asks twice."""

    def _js(self):
        path = os.path.join(ROOT, "ui", "app.js")
        return open(path, encoding="utf-8").read()

    def _html(self):
        path = os.path.join(ROOT, "ui", "index.html")
        return open(path, encoding="utf-8").read()

    def test_the_toolbar_has_a_delete_button(self):
        html = self._html()
        assert 'id="btn-delete-order"' in html
        assert "btn-danger" in html

    def test_the_confirmation_dialog_has_two_steps(self):
        html = self._html()
        js = self._js()
        assert 'id="delete-overlay"' in html
        assert 'id="btn-delete-confirm"' in html
        assert 'id="btn-delete-cancel"' in html
        # Step 1 only moves to step 2; the bridge call lives in the second one.
        assert "deleteStep = 2" in js
        assert "a.delete_order(" in js

    def test_the_button_is_disabled_until_a_row_is_selected(self):
        html = self._html()
        js = self._js()
        assert 'id="btn-delete-order" disabled' in html
        assert "function updateDeleteState()" in js
        assert "btn.disabled = isRunning || !sel" in js


class TestSelectColumnInTheUi:
    """The tick column is what feeds Delete — every piece of it must exist.

    Regression: ``renderOrderRow`` once called ``makeSelectCell`` while the
    helper had never been written, so the first row threw and the whole
    Orders table rendered empty (no rows, no checkboxes, Delete dead).
    """

    def _js(self):
        path = os.path.join(ROOT, "ui", "app.js")
        return open(path, encoding="utf-8").read()

    def _html(self):
        path = os.path.join(ROOT, "ui", "index.html")
        return open(path, encoding="utf-8").read()

    def _css(self):
        path = os.path.join(ROOT, "ui", "style.css")
        return open(path, encoding="utf-8").read()

    def test_the_tick_cell_helper_is_defined(self):
        js = self._js()
        assert "function makeSelectCell(tr, internalId)" in js
        assert 'box.className = "row-check"' in js

    def test_every_render_helper_the_row_uses_is_defined(self):
        import re

        js = self._js()
        used = set(re.findall(r"\b((?:make|render)[A-Z]\w*)\s*\(", js))
        defined = set(re.findall(r"function\s+((?:make|render)[A-Z]\w*)\s*\(", js))
        assert used, "the scan found no helper calls at all"
        assert used - defined == set(), sorted(used - defined)

    def test_the_header_box_ticks_every_visible_row(self):
        html = self._html()
        js = self._js()
        assert 'id="orders-select-all"' in html
        assert "function onOrdersSelectAll()" in js
        assert 'addEventListener("change", onOrdersSelectAll)' in js
        assert "visibleOrderRows().forEach((tr) => setRowSelected(tr, on))" in js

    def test_a_hidden_row_loses_its_tick(self):
        js = self._js()
        assert "if (tr.classList.contains(\"hidden\")) setRowSelected(tr, false);" in js

    def test_several_ticked_rows_go_through_the_bulk_call(self):
        js = self._js()
        # The bridge takes Python field names: the camelCase row state must be
        # mapped, or ``delete_orders`` sees no pairs ("no rows selected").
        assert "a.delete_orders(targets.map(" in js
        assert "internal_id: t.internalId" in js
        assert "order_id: t.orderId" in js
        assert "status: t.status || \"\"" in js
        assert "selectedRows()" in js
        assert "deleteTarget = rows.map(" in js

    def test_a_row_without_an_order_id_sends_its_status(self):
        """Ticking a FAILED row must not send an empty order id on its own."""
        js = self._js()
        assert "tr.dataset.status = String(row.status || \"\")" in js
        assert "status: tr.dataset.status || \"\"" in js
        assert "targets[0].status || \"\"" in js

    def test_the_toolbar_shows_how_many_rows_are_ticked(self):
        html = self._html()
        js = self._js()
        assert 'id="orders-selected"' in html
        assert 'pill.textContent = picked + " selected"' in js
        assert ".orders-selected" in self._css()
        assert "td.cell-select" in self._css() or "cell-select" in self._css()
        assert ".row-check" in self._css()


class TestDeleteClearsTheSqliteOverrideMirror:
    """Delete must not leave a manual-edit override behind.

    The Orders store is ``output.default_file``; ``processed`` is resume state
    and stays untouched.  ``order_edits`` is different: ``get_orders()``
    replays it over any row that still exists.  Before this fix, deleting a
    manually edited row left its override in SQLite, so a later Reprocess
    resurrected the old id / name / address with ``manual_edit=True``.
    """

    RAW = "16967,,,,FAILED,text,0.0,false,2026-11-29 10:00:00"
    FIRST = "16967,348657886798916800,priya,pune 411001,OK,text,0.9,false,2026-11-29 10:01:00"
    SECOND = "16967,348676956765407104,ravi,delhi 110001,OK,text,0.9,false,2026-11-29 10:02:00"

    def _edited_api(self, tmp_path, monkeypatch, rows):
        api, out = _api(tmp_path, monkeypatch, rows)
        for row in rows:
            parts = row.split(",")
            oid = parts[1]
            if oid:
                # Change the values so apply_order_edit really writes a mirror;
                # re-saving identical text is a no-op by design.
                api.apply_order_edit(
                    "16967", oid, "Edited " + parts[2], "Edited " + parts[3],
                    oid, "OK",
                )
            else:
                api.apply_order_edit(
                    "16967", "348657886798916800", "Priya", "12 MG Road", "", "FAILED"
                )
        return api, out

    def test_deleting_an_edited_row_removes_its_sqlite_override(
        self, tmp_path, monkeypatch
    ):
        api, out = self._edited_api(tmp_path, monkeypatch, [self.RAW])
        assert len(api._order_edits()) == 1

        result = api.delete_order("16967", "348657886798916800")

        assert result["ok"] is True
        assert api._order_edits() == []
        assert result["orders"] == []
        assert _rows(out) == []

    def test_a_reprocess_after_delete_does_not_resurrect_the_old_values(
        self, tmp_path, monkeypatch
    ):
        api, out = self._edited_api(tmp_path, monkeypatch, [self.RAW])
        api.delete_order("16967", "348657886798916800")

        # Reprocess appends the raw scan again with a newer timestamp.
        _write(out, [self.RAW.replace("10:00:00", "11:00:00")])
        fresh = main_web.Api()
        fresh.config.setdefault("output", {})["default_file"] = out
        rows = fresh.get_orders()

        assert len(rows) == 1
        assert rows[0]["internal_id"] == "16967"
        assert rows[0]["order_id"] == ""
        assert rows[0]["status"] == "FAILED"
        assert not rows[0].get("manual_edit")

    def test_a_pinned_multi_row_delete_keeps_the_sibling_and_its_override(
        self, tmp_path, monkeypatch
    ):
        api, out = self._edited_api(tmp_path, monkeypatch, [self.FIRST, self.SECOND])
        assert len(api._order_edits()) == 2

        result = api.delete_order("16967", "348676956765407104")

        assert result["ok"] is True
        assert [row["order_id"] for row in _rows(out)] == ["348657886798916800"]
        mirrors = api._order_edits()
        assert len(mirrors) == 1
        assert mirrors[0][3] == "348657886798916800"   # new_order_id

        fresh = main_web.Api()
        fresh.config.setdefault("output", {})["default_file"] = out
        rows = fresh.get_orders()
        assert len(rows) == 1
        assert rows[0]["order_id"] == "348657886798916800"
        assert rows[0]["manual_edit"] is True

    def test_the_collapsed_multi_row_deletes_every_row_and_every_override(
        self, tmp_path, monkeypatch
    ):
        # What the table sends for the id-less MULTI row: no order id and no
        # status, so the whole chat goes — never just one of its two orders.
        api, out = self._edited_api(tmp_path, monkeypatch, [self.FIRST, self.SECOND])

        result = api.delete_order("16967", "", "")

        assert result["ok"] is True
        assert result["deleted"] == 2
        assert _rows(out) == []
        assert api._order_edits() == []

    def test_resume_state_is_deliberately_left_alone(self, tmp_path, monkeypatch):
        from state.state import StateStore

        api, out = _api(tmp_path, monkeypatch, [self.FIRST])
        store = StateStore(api._order_edits_path())
        store.mark_processed(16967, {"status": "OK"})
        assert store.is_processed(16967)

        api.delete_order("16967", "348657886798916800")

        # Delete removes the *order*, not the chat's processed marker.  The
        # seller ticks Reprocess to scan it again; without that it stays done.
        assert store.is_processed(16967)
        assert _rows(out) == []

    def test_a_bulk_delete_removes_only_the_selected_overrides(
        self, tmp_path, monkeypatch
    ):
        api, out = self._edited_api(tmp_path, monkeypatch, [self.FIRST, self.SECOND])

        result = api.delete_orders([
            {"internal_id": "16967", "order_id": "348657886798916800",
             "status": "OK"},
        ])

        assert result["ok"] is True
        assert result["deleted"] == 1
        assert [row["order_id"] for row in _rows(out)] == ["348676956765407104"]
        mirrors = api._order_edits()
        assert len(mirrors) == 1
        assert mirrors[0][3] == "348676956765407104"


class TestEveryRowOffersAnEditor:
    """A collapsed MULTI row is edited by its primary key, never refused."""

    def _js(self):
        path = os.path.join(ROOT, "ui", "app.js")
        return open(path, encoding="utf-8").read()

    def test_field_pencils_are_rendered_on_every_row(self):
        js = self._js()
        field = js.split("function fillFieldCell(field, tr) {", 1)[1]
        field = field.split("function rowDate(row, mode)", 1)[0]
        assert "isMultiOrderRow" not in field
        assert "editBtn.addEventListener(\"click\", () => startFieldEdit(tr, field));" in field
        # The only return is the normal one at the end — no early guard.
        assert field.count("return td;") == 1

    def test_a_field_click_always_opens_the_editor(self):
        js = self._js()
        start = js.split("function startFieldEdit(tr, field) {", 1)[1]
        start = start.split("if (isRunning)", 1)[0]
        assert "isMultiOrderRow" not in start
        assert "showToast(\"This chat holds several orders" not in start

    def test_delete_target_still_carries_the_status_pin(self):
        js = self._js()
        assert "status: tr.dataset.status || \"\"" in js
        assert "targets[0].status || \"\"" in js
        assert "status: t.status || \"\"" in js
