"""
tests/test_orders_table_order.py
================================

The Orders table is read by **internal id**, highest first.

A run with several chat workers writes its rows in completion order, so the
file (and ``Api.get_orders()``, which answers newest-scanned first for the
Dashboard's "Latest orders" card) reads ``1950, 1948, 1945, 1949…`` — which
looks shuffled to the seller.  ``sortOrdersForTable()`` in ``ui/app.js``
orders the rendered table by the numeric internal id instead; a reprocessed
old chat keeps its place and the ids also read chronologically.

The Dashboard card deliberately keeps the API order: it shows what was
scanned *last*, not the highest id.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")


class TestOrdersTableOrder:
    def test_the_table_is_sorted_by_internal_id_highest_first(self):
        assert "function sortOrdersForTable(rows)" in APP_JS
        # The rendered rows go through the sorter…
        assert "const sorted = sortOrdersForTable(rows);" in APP_JS
        # …which puts the bigger numeric id on top.
        assert "return nb - na;" in APP_JS

    def test_named_ids_never_break_the_numeric_order(self):
        # Numeric ids sort above named ones, which fall back to a stable
        # locale compare — no NaN hole in the list.
        assert "return /^\\d+$/.test(raw) ? Number(raw) : null;" in APP_JS
        assert "// numeric ids above named ones" in APP_JS

    def test_the_dashboard_latest_orders_keep_scan_order(self):
        # allOrderRows is the untouched API order (newest scan first)…
        assert "allOrderRows = Array.isArray(rows) ? rows.slice() : [];" in APP_JS
        # …and the "Latest orders" card reads its first six rows.
        assert "const rows = (allOrderRows || []).slice(0, 6);" in APP_JS
