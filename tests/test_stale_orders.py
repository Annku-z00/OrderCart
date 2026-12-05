"""
tests/test_stale_orders.py
==========================

The Orders table reads an **append-only** output file, so a chat can leave
several rows behind:

* a ``FAILED`` row from an early run, then the real order id after a later
  **Reprocess** (chat 1935: the 15:15 run wrote ``FAILED``, the 15:32 run
  wrote ``353580116087865920``);
* the *same* row again after every reprocess that changes nothing.

Neither belongs in the seller's table: a ``FAILED`` row that sits next to a
successful one lands the chat under "Needs review" for no reason, and the
duplicates make a chat look like several orders.  ``Api.get_orders()``
collapses identical rows and hides a stale ``FAILED`` row; the file itself is
never rewritten — the seller can still Delete the row.

A chat whose **only** row is ``FAILED`` keeps it: that is the real failure to
fix.  A multi-order chat keeps one row per order id.
"""
from __future__ import annotations

import csv
import io

import pytest

import main_web
from main_web import Api

CSV_HEADER = (
    "internal_id,order_id,name,address,status,source,confidence,partial,timestamp"
)


def _api(tmp_path, monkeypatch, filename: str, lines: list[str]) -> Api:
    """An :class:`Api` pointed at a temporary output file (never the repo's)."""
    path = tmp_path / filename
    if filename.endswith(".csv"):
        body = "\n".join([CSV_HEADER, *lines]) + "\n"
    else:
        body = "\n".join(lines) + "\n"
    path.write_text(body, encoding="utf-8")

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = Api()
    api.config.setdefault("output", {})
    api.config["output"]["default_file"] = str(path)
    api.config["output"]["notepad_file"] = str(tmp_path / "notepad.txt")
    monkeypatch.setattr(api, "_licence_gate", lambda: "")
    return api


def _csv_row(
    internal_id: str,
    order_id: str = "",
    status: str = "OK",
    timestamp: str = "",
    name: str = "",
    address: str = "",
) -> str:
    # Quote through the csv module: an address like "12 MG Road, Pune" carries
    # commas and a naive join would shift every following column.
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="")
    writer.writerow(
        [internal_id, order_id, name, address, status, "image", "0.90", "false",
         timestamp]
    )
    return buffer.getvalue()


class TestStaleFailedRows:
    def test_a_failed_row_is_hidden_once_the_chat_has_an_order(self, tmp_path,
                                                              monkeypatch):
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("1935", status="FAILED", timestamp="2026-11-16 15:15:20"),
            _csv_row("1935", "353580116087865920", timestamp="2026-11-16 15:32:36"),
        ])

        rows = api.get_orders()

        assert [row["status"] for row in rows] == ["OK"]
        assert rows[0]["order_id"] == "353580116087865920"

    def test_a_failed_chat_with_no_other_row_is_still_shown(self, tmp_path,
                                                            monkeypatch):
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("12990", status="FAILED", timestamp="2026-11-16 15:15:20"),
        ])

        rows = api.get_orders()

        assert len(rows) == 1
        assert rows[0]["status"] == "FAILED"

    def test_a_failed_row_next_to_a_name_fallback_is_hidden(self, tmp_path,
                                                            monkeypatch):
        # NAME / ADDR fallback rows are extractions too — the chat did not fail.
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("1935", status="FAILED"),
            _csv_row("1935", name="Priya", status="FALLBACK_NAME"),
        ])

        rows = api.get_orders()

        assert len(rows) == 1
        assert rows[0]["status"] == "FALLBACK_NAME"

    def test_notepad_output_gets_the_same_treatment(self, tmp_path, monkeypatch):
        api = _api(tmp_path, monkeypatch, "orders.txt", [
            "1935,FAILED",
            "1935,353580116087865920",
        ])

        rows = api.get_orders()

        assert len(rows) == 1
        assert rows[0]["order_id"] == "353580116087865920"


class TestRepeatedReprocess:
    def test_an_identical_row_collapses_to_the_newest(self, tmp_path, monkeypatch):
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("1935", "353580116087865920",
                     timestamp="2026-11-16 15:32:36"),
            _csv_row("1935", "353580116087865920",
                     timestamp="2026-11-16 16:02:10"),
        ])

        rows = api.get_orders()

        assert len(rows) == 1
        assert rows[0]["timestamp"] == "2026-11-16 16:02:10"

    def test_a_multi_order_chat_keeps_every_order(self, tmp_path, monkeypatch):
        """A chat with 2+ distinct order ids collapses to ONE row: the customer's
        name (else address, else blank), flagged for review. The CSV file on disk
        keeps both ids — only the Orders table view collapses."""
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("1935", "353580116087865920"),
            _csv_row("1935", "353580116087865921"),
        ])

        rows = api.get_orders()

        # Now collapses to one row: no order_id, no name/address (single mode),
        # flagged for review as "MULTI: no name".
        assert len(rows) == 1
        row = rows[0]
        assert row["internal_id"] == "1935"
        assert row["order_id"] == ""  # no order id on a multi-order chat
        assert row["name"] == ""  # no name captured (single mode)
        assert row["address"] == ""  # no address captured (single mode)
        assert row["ambiguous"] is True  # flagged for review
        assert "MULTI" in row["review_reason"]  # MULTI: no name

    def test_a_changed_name_is_not_collapsed(self, tmp_path, monkeypatch):
        # Different values are a real change, not a repeated scan.
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("1935", name="Priya Sharma"),
            _csv_row("1935", name="P. Sharma"),
        ])

        assert len(api.get_orders()) == 2

    def test_a_trunc_row_and_its_completed_row_both_stay(self, tmp_path,
                                                         monkeypatch):
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("1935", "TRUNC:353580"),
            _csv_row("1935", "353580116087865920"),
        ])

        assert len(api.get_orders()) == 2


class TestTheCropThatReachedTheBand:
    """Chat 2446: the customer sent 18 digits and its 16-digit head.

    Both rows are in the append-only file.  Before, the two ids looked like a
    multi-order chat and the table replaced the order id with the name.
    """

    FULL = "354860076169629184"
    CROP = "3548600761696291"  # the leading 16 digits of FULL

    def test_the_two_rows_are_one_order(self, tmp_path, monkeypatch):
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("2446", self.FULL, timestamp="2026-11-19 18:34:49"),
            _csv_row("2446", self.CROP, name="Subhajit Panja",
                     address="chand chok, West Bengal, 711412",
                     timestamp="2026-11-19 18:34:49"),
        ])

        rows = api.get_orders()

        assert len(rows) == 1
        assert rows[0]["order_id"] == self.FULL
        assert rows[0]["name"] == "Subhajit Panja"
        assert rows[0]["address"] == "chand chok, West Bengal, 711412"
        assert rows[0]["ambiguous"] is False
        assert rows[0]["review_reason"] == ""

    def test_a_trunc_row_is_never_folded(self, tmp_path, monkeypatch):
        """A cut-off id may be a different order - the table keeps it."""
        api = _api(tmp_path, monkeypatch, "orders.csv", [
            _csv_row("2446", self.FULL),
            _csv_row("2446", "TRUNC:" + self.CROP, status="TRUNC"),
        ])

        assert len(api.get_orders()) == 2

