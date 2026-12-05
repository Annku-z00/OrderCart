"""
tests/test_order_delete_by_date.py
==================================

Orders → **Delete by date**: the seller picks one or more dates in the Orders
date filter and deletes every order from them.

What must hold:

* only rows whose **day** matches are removed — a row at ``23:59:59`` belongs
  to that day and a row at ``00:00:00`` to the next one;
* the comparison is the same one the table uses (``timestamp[:10]``), so no
  timezone conversion can move a row to the neighbouring day;
* ``mode="last"`` follows the state DB's latest scan (what the filter shows),
  ``mode="order"`` follows the row's own timestamp;
* a multi-order chat loses every row from that day;
* the SQLite ``order_edits`` overrides go with the rows, so a Reprocess cannot
  resurrect them;
* a bad date, an empty selection, a run in progress and "nothing matched" are
  clear errors and never rewrite the file;
* a CSV that carries a UTF-8 BOM is still matched (the delete used to read it
  as plain utf-8 and silently miss every row).

Everything runs offline against ``tmp_path`` output files.
"""

from __future__ import annotations

import csv
import logging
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


def _write(path, rows, bom=False):
    encoding = "utf-8-sig" if bom else "utf-8"
    with open(path, "w", encoding=encoding, newline="") as fh:
        fh.write(HEADER)
        for row in rows:
            fh.write(row + "\n")


def _rows(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _api(tmp_path, monkeypatch, rows, bom=False):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    out = os.path.join(str(tmp_path), "orders.csv")
    _write(out, rows, bom=bom)
    api.config.setdefault("output", {})
    api.config["output"]["default_file"] = out
    api.config["output"]["notepad_file"] = ""
    return api, out


THIRD = "16766,348657886798916800,priya,pune 411001,OK,image,0.9,false," \
        "2026-11-03 12:00:00"
LATE = "16768,348537632420348,sachin,mumbai 400001,OK,image,0.9,false," \
       "2026-11-03 23:59:59"
FOURTH = "16767,348676956765407104,ravi,delhi 110001,OK,image,0.9,false," \
         "2026-11-04 09:00:00"
MIDNIGHT = "16769,348600000000000001,meena,jaipur 302001,OK,image,0.9,false," \
           "2026-11-04 00:00:00"


class TestDeleteByDate:
    def test_only_the_selected_day_goes(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path, monkeypatch, [THIRD, LATE, FOURTH, MIDNIGHT]
        )

        result = api.delete_orders_by_date(["2026-11-03"])

        assert result["ok"] is True, result
        assert result["deleted"] == 2
        assert [row["internal_id"] for row in _rows(out)] == ["16767", "16769"]
        assert [row["internal_id"] for row in result["orders"]] == [
            "16767", "16769",
        ]

    def test_the_midnight_boundary_is_not_off_by_one(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path, monkeypatch, [LATE, MIDNIGHT]
        )

        assert api.delete_orders_by_date(["2026-11-04"])["deleted"] == 1
        assert [row["internal_id"] for row in _rows(out)] == ["16768"]

    def test_several_dates_go_in_one_rewrite(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path, monkeypatch, [THIRD, LATE, FOURTH, MIDNIGHT]
        )

        result = api.delete_orders_by_date(["2026-11-03", "2026-11-04"])

        assert result["ok"] is True, result
        assert result["deleted"] == 4
        assert _rows(out) == []
        assert result["dates"] == ["2026-11-03", "2026-11-04"]

    def test_a_multi_order_chat_loses_every_row_of_that_day(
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

        result = api.delete_orders_by_date(["2026-11-03"])

        assert result["ok"] is True, result
        assert result["deleted"] == 2
        assert _rows(out) == []

    def test_last_scanned_mode_follows_the_state_db(self, tmp_path, monkeypatch):
        from state.state import StateStore

        api, out = _api(tmp_path, monkeypatch, [FOURTH])
        store = StateStore(api._order_edits_path())
        store.mark_processed(16767, {"status": "OK"},
                             timestamp="2026-11-05 08:00:00")
        store.close()

        result = api.delete_orders_by_date(["2026-11-05"], mode="last")

        assert result["ok"] is True, result
        assert result["deleted"] == 1
        assert _rows(out) == []

    def test_order_mode_ignores_the_last_scanned_date(
        self, tmp_path, monkeypatch
    ):
        from state.state import StateStore

        api, out = _api(tmp_path, monkeypatch, [FOURTH])
        store = StateStore(api._order_edits_path())
        store.mark_processed(16767, {"status": "OK"},
                             timestamp="2026-11-05 08:00:00")
        store.close()

        # The row itself was written on the 4th, so the 5th has nothing.
        result = api.delete_orders_by_date(["2026-11-05"], mode="order")
        assert result["ok"] is False
        assert "no orders from 2026-11-05" in result["error"]
        assert len(_rows(out)) == 1

        assert api.delete_orders_by_date(
            ["2026-11-04"], mode="order"
        )["deleted"] == 1

    def test_an_invalid_date_is_refused_and_nothing_is_deleted(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [THIRD])
        before = open(out, encoding="utf-8").read()

        result = api.delete_orders_by_date(["2026-13-01"])

        assert result["ok"] is False
        assert "not a date" in result["error"]
        assert open(out, encoding="utf-8").read() == before

    def test_an_empty_selection_is_a_clear_error(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [THIRD])
        before = open(out, encoding="utf-8").read()

        for value in ([], [""], ["__all__"]):
            result = api.delete_orders_by_date(value)
            assert result["ok"] is False
            assert "pick at least one date" in result["error"]
        assert open(out, encoding="utf-8").read() == before

    def test_a_run_in_progress_blocks_the_delete(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [THIRD])
        api._running.set()

        result = api.delete_orders_by_date(["2026-11-03"])

        assert result["ok"] is False
        assert "run is in progress" in result["error"]
        assert len(_rows(out)) == 1

    def test_a_day_with_no_rows_is_reported(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [THIRD])
        before = open(out, encoding="utf-8").read()

        result = api.delete_orders_by_date(["2026-11-09"])

        assert result["ok"] is False
        assert "no orders from 2026-11-09" in result["error"]
        assert open(out, encoding="utf-8").read() == before

    def test_a_missing_output_file_is_a_clear_error(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [THIRD])
        os.remove(out)

        result = api.delete_orders_by_date(["2026-11-03"])

        assert result["ok"] is False
        assert "does not exist" in result["error"]

    def test_a_bom_csv_is_still_matched(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [THIRD, FOURTH], bom=True)

        result = api.delete_orders_by_date(["2026-11-03"])

        assert result["ok"] is True, result
        assert result["deleted"] == 1
        assert [row["internal_id"] for row in _rows(out)] == ["16767"]

    def test_the_sqlite_override_goes_with_the_row(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [THIRD])

        edited = api.apply_order_edit(
            "16766", None, "Priya Sharma", "12 MG Road", "348657886798916800",
            "OK",
        )
        assert edited["ok"] is True, edited
        assert len(api._order_edits()) == 1

        result = api.delete_orders_by_date(["2026-11-03"])

        assert result["ok"] is True, result
        assert api._order_edits() == []
        assert _rows(out) == []
        assert result["orders"] == []

    def test_the_audit_trail_names_the_dates(self, tmp_path, monkeypatch, caplog):
        api, _ = _api(tmp_path, monkeypatch, [THIRD])

        with caplog.at_level(logging.INFO, logger="ordercart"):
            api.delete_orders_by_date(["2026-11-03"])

        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "event=orders_deleted_by_date" in text
        assert "dates=2026-11-03" in text
        assert "mode=last" in text


class TestDeleteByDateUi:
    """The button, the bridge call and the two-step confirmation are wired."""

    def _html(self):
        return open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8").read()

    def _js(self):
        return open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8").read()

    def test_the_toolbar_has_a_delete_by_date_button(self):
        html = self._html()
        assert 'id="btn-delete-date" disabled' in html
        assert "Delete by date" in html

    def test_the_button_opens_the_same_two_step_dialog(self):
        js = self._js()
        assert "function onDeleteByDateClick()" in js
        assert 'addEventListener("click", onDeleteByDateClick)' in js
        assert "deleteByDate = { dates, mode: dateMode() }" in js
        assert "deleteStep = 1;" in js

    def test_the_bridge_call_passes_the_dates_and_the_filter_mode(self):
        js = self._js()
        assert "a.delete_orders_by_date(byDate.dates, byDate.mode)" in js
        assert 'selectedOrderDates().filter((day) => day && day !== "__all__")' in js

    def test_the_button_needs_a_concrete_date_and_no_run(self):
        js = self._js()
        state = js.split("function updateDeleteState()", 1)[1].split("\n}", 1)[0]
        assert 'dateBtn.disabled = isRunning || dates.length === 0' in state
        assert 'day !== "__all__"' in state

    def test_closing_the_dialog_clears_the_date_selection(self):
        js = self._js()
        close = js.split("function closeDeleteConfirm()", 1)[1].split("\n}", 1)[0]
        assert "deleteByDate = null;" in close
        assert "deleteTarget = null;" in close

    def test_a_refresh_after_the_delete_repaints_the_table(self):
        js = self._js()
        run = js.split("async function runDelete()", 1)[1]
        # The delete flow repaints through applyServerOrders (the shared
        # server-state paint) instead of a raw loadOrders/renderOrders cycle.
        assert "applyServerOrders(res.orders)" in run
        assert 'appendLog("WARNING: " + res.warning)' in run


class TestDeleteDatabaseErrors:
    """A DB failure after the file rewrite is reported, never hidden.

    The rows are already gone from ``output.default_file``; pretending the
    whole delete failed would make the seller repeat it.  The answer keeps
    ``ok`` but carries ``db_error`` + ``warning`` so the UI can say what is
    still stale in SQLite.
    """

    def test_a_bulk_delete_reports_a_mirror_error(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [THIRD, FOURTH])
        monkeypatch.setattr(
            api, "_delete_order_edit_mirrors",
            lambda pairs: "database is locked",
        )

        result = api.delete_orders([
            {"internal_id": "16766", "order_id": "348657886798916800",
             "status": "OK"},
        ])

        assert result["ok"] is True, result
        assert result["deleted"] == 1
        assert result["db_error"] == "database is locked"
        assert "orders database" in result["warning"]
        assert [row["internal_id"] for row in _rows(out)] == ["16767"]

    def test_delete_by_date_reports_a_mirror_error(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [THIRD])
        monkeypatch.setattr(
            api, "_delete_order_edit_mirrors",
            lambda pairs: "database is locked",
        )

        result = api.delete_orders_by_date(["2026-11-03"])

        assert result["ok"] is True, result
        assert result["deleted"] == 1
        assert result["db_error"] == "database is locked"
        assert "orders database" in result["warning"]
        assert _rows(out) == []
