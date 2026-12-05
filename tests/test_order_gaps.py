"""
tests/test_order_gaps.py
========================

Missing internal ids are two different problems in two different surfaces:

* the Orders **table** keeps 1-9 missing ids as quiet one-line placeholders,
  but collapses 10+ into a single labelled separator so a large hole cannot
  bury the real orders.  Gap rows never survive a search / status / date
  filter.
* the **Notepad (.txt) export** is purely positional: line N is internal chat
  N.  Every skipped id keeps its completely blank line, whatever the gap
  size, so Notepad++'s gutter still matches the chat id 1-to-1.

The JS half is asserted statically (there is no JS test runner); the export
half runs against a real CSV with a 19-id hole.
"""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

HEADER = (
    "internal_id,order_id,name,address,status,source,confidence,"
    "partial,timestamp\n"
)


def _read(name):
    with open(os.path.join(ROOT, "ui", name), encoding="utf-8") as fh:
        return fh.read()


class TestSplitGapUi:
    def test_small_gaps_get_one_quiet_row_per_id(self):
        js = _read("app.js")
        assert "const GAP_COLLAPSE_AT = 10;" in js
        block = js.split("const GAP_COLLAPSE_AT = 10;", 1)[1]
        render = block.split("function renderOrders(rows)", 1)[1]
        assert "if (gap >= GAP_COLLAPSE_AT) {" in render
        small = render.split("if (gap >= GAP_COLLAPSE_AT) {", 1)[1]
        assert "for (let missing = currentId - 1; missing > nextId; missing--)" in small
        # The old "skip anything over 50" rule would leave a giant blank hole.
        assert "gap > 50" not in render

    def test_large_gaps_collapse_into_one_labelled_separator(self):
        js = _read("app.js")
        gap_fn = js.split("function renderGapRow(id, count, from, to)", 1)[1]
        gap_fn = gap_fn.split("\n}", 1)[0]
        assert 'tr.className = "gap-row" + (collapsed ? " is-collapsed" : "")' in gap_fn
        assert 'tr.dataset.gapCollapsed = String(count)' in gap_fn
        assert '" IDs hidden (" + from + "–" + to + ")"' in gap_fn
        assert "renderGapRow(nextId + 1, gap, nextId + 1, currentId - 1)" in js

    def test_gap_rows_are_hidden_by_search_and_status_filters(self):
        js = _read("app.js")
        filt = js.split("function filterOrders()", 1)[1].split("\n}", 1)[0]
        assert 'tr.dataset.gap === "1")' in filt
        assert 'tr.classList.toggle("hidden", Boolean(term || reviewOnly || dates.size))' in filt

    def test_gap_rows_are_compact_and_never_tickable(self):
        css = _read("style.css")
        gap = css.split(".orders-table tbody tr.gap-row td {", 1)[1].split("}", 1)[0]
        assert "height: 28px" in gap
        assert "height: 52px" not in css.split(".gap-id {", 1)[0][-400:]
        collapsed = css.split(".orders-table tbody tr.gap-row.is-collapsed td {", 1)[1]
        assert "height: 24px" in collapsed.split("}", 1)[0]
        js = _read("app.js")
        row_click = js.split("function onOrdersRowClick(e)", 1)[1].split("\n}", 1)[0]
        assert 'tr.dataset.gap === "1"' in row_click


class TestNotepadGapAlignment:
    def test_a_19_id_gap_keeps_every_blank_line(self, tmp_path, monkeypatch):
        import main_web

        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        out = os.path.join(str(tmp_path), "orders.csv")
        with open(out, "w", encoding="utf-8", newline="") as fh:
            fh.write(HEADER)
            # Chats 1330 and 1350: 19 missing ids between them.
            fh.write("1330,342222,radha,city,OK,image,0.9,false,"
                     "2026-10-21 12:00:00\n")
            fh.write("1350,342333,meera,city,OK,image,0.9,false,"
                     "2026-10-22 12:00:00\n")
        api.config.setdefault("output", {})
        api.config["output"]["default_file"] = out

        result = api.export_orders_as("notepad", [main_web.ALL_DATES], "order")

        assert result["ok"] is True, result
        with open(result["path"], encoding="utf-8") as fh:
            lines = fh.read().split("\n")
        assert len(lines) >= 1350
        assert lines[1329] == "342222"              # chat 1330, line 1330
        assert all(line == "" for line in lines[1330:1349])  # 19 blank lines
        assert lines[1349] == "342333"              # chat 1350, line 1350

    @pytest.mark.parametrize("gap_size", [1, 5, 10, 50])
    def test_export_alignment_does_not_shrink_as_the_gap_grows(
        self, tmp_path, monkeypatch, gap_size
    ):
        import main_web

        monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
        api = main_web.Api()
        out = os.path.join(str(tmp_path), "orders.csv")
        high = 100 + gap_size + 1
        with open(out, "w", encoding="utf-8", newline="") as fh:
            fh.write(HEADER)
            fh.write("100,111,radha,city,OK,image,0.9,false,"
                     "2026-10-21 12:00:00\n")
            fh.write(f"{high},222,meera,city,OK,image,0.9,false,"
                     "2026-10-21 12:00:00\n")
        api.config.setdefault("output", {})
        api.config["output"]["default_file"] = out

        result = api.export_orders_as("notepad", [main_web.ALL_DATES], "order")
        with open(result["path"], encoding="utf-8") as fh:
            lines = fh.read().split("\n")
        assert lines[99] == "111"
        assert all(line == "" for line in lines[100:high - 1])
        assert lines[high - 1] == "222"
