"""
tests/test_account_export.py
============================

Multi-account tagging + per-account / per-range export.

Two WhatsApp accounts share one append-only ``orders.csv``.  Each row is now
tagged with the ``account`` that scanned it, and the Excel/CSV export can be
narrowed to one account and/or a span of internal ids.  The Notepad / TXT
export is **deliberately untouched** — it is the positional, date-scoped list
whose rows carry no account, so its rules must not change.
"""

from __future__ import annotations

import os

import pytest

from output.csv_writer import CSV_HEADER, CSVWriter


# ---------------------------------------------------------------------------
# The writer tags every row with its account
# ---------------------------------------------------------------------------
class TestAccountColumn:
    def test_account_is_a_csv_column(self):
        assert "account" in CSV_HEADER

    def test_write_result_persists_the_account(self, tmp_path):
        path = str(tmp_path / "orders.csv")
        writer = CSVWriter(path)
        writer.write_result(12988, {
            "type": "OK", "order_id": "342169589629518912",
            "name": "punitha", "address": "karur", "source": "image",
            "confidence": 0.95, "account": "jeet",
        }, timestamp="2026-10-21 12:00:00")

        rows = writer.read_rows()
        assert len(rows) == 1
        assert rows[0]["account"] == "jeet"

    def test_account_defaults_to_blank_when_absent(self, tmp_path):
        path = str(tmp_path / "orders.csv")
        writer = CSVWriter(path)
        writer.write_result(1, {"type": "OK", "order_id": "123"}, timestamp="t")

        assert writer.read_rows()[0]["account"] == ""

    def test_two_accounts_coexist_in_one_file(self, tmp_path):
        path = str(tmp_path / "orders.csv")
        writer = CSVWriter(path)
        writer.write_result(1935, {"type": "OK", "order_id": "111",
                                   "account": "jeet"}, timestamp="t1")
        writer.write_result(2150, {"type": "OK", "order_id": "222",
                                   "account": "hello"}, timestamp="t2")

        accounts = {r["internal_id"]: r["account"] for r in writer.read_rows()}
        assert accounts == {"1935": "jeet", "2150": "hello"}


# ---------------------------------------------------------------------------
# The Excel/CSV export honours account + id-range filters
# ---------------------------------------------------------------------------
def _write_shared_csv(path: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write("internal_id,order_id,name,address,status,source,confidence,"
                 "partial,timestamp,account\n")
        fh.write("1935,111,ann,addr1,OK,image,0.9,false,2026-10-21 12:00:00,jeet\n")
        fh.write("1950,222,bob,addr2,OK,image,0.9,false,2026-10-21 12:00:01,jeet\n")
        fh.write("2150,333,cara,addr3,OK,image,0.9,false,2026-10-21 12:00:02,hello\n")


class TestAccountRangeExport:
    def _api(self, tmp_path, monkeypatch):
        import main_web

        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        out = os.path.join(str(tmp_path), "orders.csv")
        _write_shared_csv(out)
        api.config.setdefault("output", {})
        api.config["output"]["default_file"] = out
        return api

    def test_account_filter_exports_only_that_account(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as("csv", account="jeet")

        assert result["ok"] is True
        assert result["rows"] == 2
        with open(result["path"], encoding="utf-8-sig") as fh:
            content = fh.read()
        assert "1935" in content and "1950" in content
        assert "2150" not in content

    def test_id_range_filter_exports_only_that_span(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as("csv", id_range=(2000, 2999))

        assert result["ok"] is True
        assert result["rows"] == 1
        with open(result["path"], encoding="utf-8-sig") as fh:
            content = fh.read()
        assert "2150" in content
        assert "1935" not in content and "1950" not in content

    def test_account_and_range_combine_with_and(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        # jeet owns 1935/1950, but only 1935 is inside 1900-1940.
        result = api.export_orders_as("csv", account="jeet", id_range=(1900, 1940))

        assert result["ok"] is True
        assert result["rows"] == 1
        with open(result["path"], encoding="utf-8-sig") as fh:
            assert "1935" in fh.read()

    def test_untagged_rows_never_match_an_account_filter(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        out = api.config["output"]["default_file"]
        with open(out, "a", encoding="utf-8", newline="") as fh:
            # A legacy row written before the account column existed.
            fh.write("2001,444,dan,addr4,OK,image,0.9,false,2026-10-21 12:00:03,\n")

        result = api.export_orders_as("csv", account="jeet")

        assert result["rows"] == 2
        with open(result["path"], encoding="utf-8-sig") as fh:
            content = fh.read()
        assert "2001" not in content

    def test_no_filter_exports_every_account(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as("csv")

        assert result["ok"] is True
        assert result["rows"] == 3

    def test_export_carries_an_account_column(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as("csv")

        with open(result["path"], encoding="utf-8-sig") as fh:
            header = fh.readline().strip()
        assert "account" in header.lower()

    def test_an_empty_filter_result_is_reported(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as("csv", account="nobody")

        assert result["ok"] is False
        assert "no orders" in result["error"].lower()


# ---------------------------------------------------------------------------
# The Notepad / TXT export honours the filters but keeps its positional rules
# ---------------------------------------------------------------------------
class TestNotepadFilters:
    def _api(self, tmp_path, monkeypatch):
        import main_web

        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        out = os.path.join(str(tmp_path), "orders.csv")
        _write_shared_csv(out)
        api.config.setdefault("output", {})
        api.config["output"]["default_file"] = out
        return api

    def test_id_range_narrows_the_notepad_list(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as(
            "notepad", ["2026-10-21"], "last", id_range=(1900, 1940),
        )

        assert result["ok"] is True
        # Only 1935 sits inside 1900-1940, so exactly one value is exported.
        assert result["rows"] == 1
        with open(result["path"], encoding="utf-8") as fh:
            lines = fh.read().split("\n")
        # Positional skeleton is preserved: line 1935 (index 1934) holds the
        # value; 1950 and 2150 stay blank.
        assert lines[1934] == "111"
        assert lines[1949] == ""
        assert lines[2149] == ""
        assert lines[:1934] == [""] * 1934

    def test_account_narrows_the_notepad_list(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as(
            "notepad", ["2026-10-21"], "last", account="hello",
        )

        assert result["ok"] is True
        assert result["rows"] == 1
        with open(result["path"], encoding="utf-8") as fh:
            lines = fh.read().split("\n")
        assert lines[2149] == "333"
        assert lines[1934] == "" and lines[1949] == ""

    def test_notepad_export_still_requires_a_date(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as("notepad", None, "last", account="jeet")

        assert result["ok"] is False
        assert "select a date" in result["error"].lower()

    def test_notepad_without_filters_exports_every_id(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        result = api.export_orders_as("notepad", ["2026-10-21"], "last")

        assert result["ok"] is True
        assert result["rows"] == 3
