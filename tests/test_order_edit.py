"""
tests/test_order_edit.py
========================

Orders → **row editor**: the ``⋯`` in the Actions column opens one editor for
Order ID, Name and Address and saves them in a **single** atomic rewrite of the
output file.

What must hold:

* all three fields land in the CSV columns (``order_id`` / ``name`` /
  ``address``), one row rewritten, header intact;
* the edit is pinned to the row the seller opened — a chat can carry several
  orders, so an unpinned edit of a multi-row chat is refused instead of
  rewriting every order of that chat;
* a row with no order id (``FAILED`` / a name or address fallback) is pinned by
  its status;
* an empty or non-numeric order id is refused (delete the row instead), and a
  name / address keeps its multi-line shape (``|``-joined in the CSV);
* the row's **timestamp is preserved** so the edited row never becomes the
  chat's "newest scan" and hides its siblings;
* nothing is written while a run is appending rows;
* the plain ``id,value`` layout refuses a name / address next to an order id
  (that file holds one value per chat) instead of silently dropping the edit;
* the UI half (markup + JS wiring) is asserted statically, because there is no
  JS test runner in this repo.

Everything runs offline against ``tmp_path`` output files.
"""

from __future__ import annotations

import csv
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


def _write(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(HEADER)
        for row in rows:
            fh.write(row + "\n")


def _rows(path):
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _api(tmp_path, monkeypatch, rows, name="orders.csv"):
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = main_web.Api()
    out = os.path.join(str(tmp_path), name)
    if name.lower().endswith(".csv"):
        _write(out, rows)
    else:
        with open(out, "w", encoding="utf-8", newline="") as fh:
            fh.write("\n".join(rows) + "\n")
    api.config.setdefault("output", {})
    api.config["output"]["default_file"] = out
    api.config["output"]["notepad_file"] = ""
    return api, out


SINGLE = "16766,348657886798916800,priya,pune 411001,OK,image,0.9,false," \
         "2026-11-03 12:00:00"
OTHER = "16767,348676956765407104,ravi,delhi 110001,OK,image,0.9,false," \
        "2026-11-03 12:01:00"


class TestApplyOrderEdit:
    def test_name_and_address_land_in_their_columns(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [SINGLE, OTHER])

        result = api.apply_order_edit(
            "16766",
            "348657886798916800",
            "Priya Sharma",
            "12 MG Road|Pune 411001",
            "348657886798916800",
            "OK",
        )

        assert result["ok"] is True, result
        assert result["changed"] == 2
        assert result["fields"] == ["address", "name"]
        rows = _rows(out)
        assert rows[0]["name"] == "Priya Sharma"
        assert rows[0]["address"] == "12 MG Road|Pune 411001"
        assert rows[0]["source"] == "manual"
        # The untouched row is byte-identical.
        assert rows[1]["name"] == "ravi"
        assert rows[1]["source"] == "image"
        # The refreshed rows come back for the table, already updated.
        table = {r["internal_id"]: r for r in result["orders"]}
        assert table["16766"]["name"] == "Priya Sharma"

    def test_the_order_id_is_normalised_and_the_status_becomes_ok(
        self, tmp_path, monkeypatch
    ):
        failed = "16770,,,pune 411001,FAILED,image,0.5,false,2026-11-03 12:00:00"
        api, out = _api(tmp_path, monkeypatch, [failed])

        result = api.apply_order_edit(
            "16770", "# 3486 5788 6798 9168", None, None, "", "FAILED"
        )

        assert result["ok"] is True, result
        row = _rows(out)[0]
        assert row["order_id"] == "3486578867989168"
        assert row["status"] == "OK"

    def test_a_newline_address_is_stored_as_the_csv_pipe_form(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        result = api.apply_order_edit(
            "16766", None, None, "12 MG Road\nPune 411001\r\n411001",
            "348657886798916800", "OK",
        )

        assert result["ok"] is True, result
        assert _rows(out)[0]["address"] == "12 MG Road|Pune 411001|411001"

    def test_only_the_ends_are_trimmed_from_names_and_addresses(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        result = api.apply_order_edit(
            "16766", None, "  Priya  Sharma  ", "  12  MG Road, Pune \n 411001  ",
            "348657886798916800", "OK",
        )

        assert result["ok"] is True, result
        row = _rows(out)[0]
        assert row["name"] == "Priya  Sharma"
        assert row["address"] == "12  MG Road, Pune | 411001"

    def test_the_timestamp_is_preserved_so_siblings_stay_visible(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        api.apply_order_edit(
            "16766", None, "Priya Sharma", None, "348657886798916800", "OK"
        )

        assert _rows(out)[0]["timestamp"] == "2026-11-03 12:00:00"

    def test_an_unpinned_edit_of_a_multi_order_chat_is_refused(
        self, tmp_path, monkeypatch
    ):
        second = "16766,348657886798916801,priya,pune 411001,OK,image,0.9," \
                 "false,2026-11-03 12:00:00"
        api, out = _api(tmp_path, monkeypatch, [SINGLE, second])

        result = api.apply_order_edit("16766", None, "Priya Sharma", None)

        assert result["ok"] is False
        assert "holds 2 rows" in result["error"]
        # Nothing was written.
        assert _rows(out)[0]["name"] == "priya"
        assert _rows(out)[1]["name"] == "priya"

    def test_the_order_id_pins_one_row_of_a_multi_order_chat(
        self, tmp_path, monkeypatch
    ):
        second = "16766,348657886798916801,priya,pune 411001,OK,image,0.9," \
                 "false,2026-11-03 12:00:00"
        api, out = _api(tmp_path, monkeypatch, [SINGLE, second])

        result = api.apply_order_edit(
            "16766", None, "Priya Sharma", None, "348657886798916801", "OK"
        )

        assert result["ok"] is True, result
        rows = _rows(out)
        assert rows[0]["name"] == "priya"
        assert rows[1]["name"] == "Priya Sharma"

    def test_a_row_without_an_order_id_is_pinned_by_its_status(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        with open(out, "a", encoding="utf-8", newline="") as fh:
            fh.write(
                "16766,,,old address,FALLBACK_ADDRESS,image,0.4,false,"
                "2026-11-03 12:00:00\n"
            )

        result = api.apply_order_edit(
            "16766", None, None, "new address", "", "FALLBACK_ADDRESS"
        )

        assert result["ok"] is True, result
        rows = _rows(out)
        assert rows[0]["address"] == "pune 411001"
        assert rows[1]["address"] == "new address"

    def test_an_empty_order_id_is_refused(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        result = api.apply_order_edit(
            "16766", "   ", None, None, "348657886798916800", "OK"
        )

        assert result["ok"] is False
        assert "cannot be empty" in result["error"]
        assert _rows(out)[0]["order_id"] == "348657886798916800"

    def test_a_failed_row_can_be_filled_with_only_a_name(
        self, tmp_path, monkeypatch
    ):
        failed = "16770,,,pune 411001,FAILED,image,0.5,false,2026-11-03 12:00:00"
        api, out = _api(tmp_path, monkeypatch, [failed])

        result = api.apply_order_edit(
            "16770", "", "Priya Sharma", "", "", "FAILED"
        )

        assert result["ok"] is True, result
        row = _rows(out)[0]
        assert row["order_id"] == ""
        assert row["name"] == "Priya Sharma"
        assert row["status"] == "FALLBACK_NAME"

    @pytest.mark.parametrize("value", ["abc", "12ab34", "12"])
    def test_a_non_order_id_is_refused(self, tmp_path, monkeypatch, value):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        result = api.apply_order_edit(
            "16766", value, None, None, "348657886798916800", "OK"
        )

        assert result["ok"] is False
        assert _rows(out)[0]["order_id"] == "348657886798916800"

    def test_a_trunc_prefix_must_carry_digits(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])

        result = api.apply_order_edit(
            "16766", "TRUNC:12ab", None, None, "348657886798916800", "OK"
        )

        assert result["ok"] is False
        assert "TRUNC:" in result["error"]

    def test_nothing_is_written_while_a_run_is_active(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        api._running.set()

        result = api.apply_order_edit(
            "16766", None, "Priya Sharma", None, "348657886798916800", "OK"
        )

        assert result["ok"] is False
        assert "run is in progress" in result["error"]
        assert _rows(out)[0]["name"] == "priya"

    def test_an_unchanged_save_touches_nothing(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        before = os.path.getmtime(out)

        result = api.apply_order_edit(
            "16766", "348657886798916800", "priya", "pune 411001",
            "348657886798916800", "OK",
        )

        assert result["ok"] is True
        assert result["changed"] == 0
        assert os.path.getmtime(out) == before

    def test_an_unknown_chat_is_reported(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])

        result = api.apply_order_edit("99999", None, "x", None)

        assert result["ok"] is False
        assert "not in the output file" in result["error"]

    def test_a_stale_pin_is_reported(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])

        result = api.apply_order_edit(
            "16766", None, "Priya", None, "348657886798916899", "OK"
        )

        assert result["ok"] is False
        assert "no longer in the output file" in result["error"]

    def test_a_saved_edit_survives_a_restart(self, tmp_path, monkeypatch):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        api.apply_order_edit(
            "16766", None, "Priya Sharma", None, "348657886798916800", "OK"
        )

        # A fresh Api (i.e. a restart) reads the saved values from the file.
        again = main_web.Api()
        again.config = dict(api.config)
        rows = {r["internal_id"]: r for r in again.get_orders()}
        assert rows["16766"]["name"] == "Priya Sharma"
        assert rows["16766"]["address"] == "pune 411001"


class TestSqliteMirror:
    def test_an_edit_survives_a_file_rewrite_with_the_old_values(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        result = api.apply_order_edit(
            "16766", None, "Priya Sharma", "12 MG Road|Pune",
            "348657886798916800", "OK",
        )
        assert result["ok"] is True, result

        # Simulate a reprocess restoring the old scan data to the CSV.
        _write(out, [SINGLE])
        again = main_web.Api()
        again.config = dict(api.config)
        row = next(r for r in again.get_orders() if r["internal_id"] == "16766")

        assert row["name"] == "Priya Sharma"
        assert row["address"] == "12 MG Road|Pune"
        assert row.get("manual_edit") is True

    def test_a_newer_scan_takes_back_over_from_the_mirror(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        api.apply_order_edit(
            "16766", None, "Priya Sharma", None, "348657886798916800", "OK"
        )
        # A later reprocess writes a newer timestamp with the freshly read name.
        _write(out, [
            "16766,348657886798916800,priya,pune 411001,OK,image,0.9,false,"
            "2030-01-01 09:00:00"
        ])
        again = main_web.Api()
        again.config = dict(api.config)
        row = next(r for r in again.get_orders() if r["internal_id"] == "16766")

        assert row["name"] == "priya"
        assert not row.get("manual_edit")


class TestEmptyCells:
    """A FAILED / fallback row shows "—" in all three cells; those dashes are
    the fields the seller most often fills by hand.  Saving into one must
    persist just like an edit of a populated cell."""

    EMPTY = "16770,,,pune 411001,FAILED,image,0.5,false,2026-11-03 12:00:00"

    def test_an_empty_order_id_can_be_filled_and_survives_a_restart(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [self.EMPTY])
        result = api.apply_correction("16770", "3486578867989168", "")

        assert result["ok"] is True, result
        row = _rows(out)[0]
        assert row["order_id"] == "3486578867989168"
        assert row["status"] == "OK"

        again = main_web.Api()
        again.config = dict(api.config)
        assert again.get_orders()[0]["order_id"] == "3486578867989168"

    def test_the_filled_order_id_survives_a_reprocess_restoring_failed(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [self.EMPTY])
        assert api.apply_correction("16770", "3486578867989168", "")["ok"]

        # A reprocess rewrites the chat with its old empty / FAILED values.
        _write(out, [self.EMPTY])
        again = main_web.Api()
        again.config = dict(api.config)
        row = again.get_orders()[0]

        assert row["order_id"] == "3486578867989168"
        assert row.get("manual_edit") is True

    @pytest.mark.parametrize("field,value,status", [
        ("name", "Priya Sharma", "FALLBACK_NAME"),
        ("address", "12 MG Road|Pune", "FALLBACK_ADDRESS"),
    ])
    def test_an_empty_name_or_address_can_be_filled_and_survives_a_restart(
        self, tmp_path, monkeypatch, field, value, status
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [self.EMPTY])
        draft = {"order_id": "", "name": "", "address": ""}
        draft[field] = value
        result = api.apply_order_edit(
            "16770", draft["order_id"], draft["name"], draft["address"],
            "", "FAILED",
        )

        assert result["ok"] is True, result
        assert _rows(out)[0][field] == value
        assert _rows(out)[0]["status"] == status

        again = main_web.Api()
        again.config = dict(api.config)
        assert again.get_orders()[0][field] == value

    def test_an_empty_name_survives_a_reprocess_restoring_failed(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [self.EMPTY])
        assert api.apply_order_edit(
            "16770", "", "Priya Sharma", "", "", "FAILED"
        )["ok"]

        _write(out, [self.EMPTY])
        again = main_web.Api()
        again.config = dict(api.config)
        row = again.get_orders()[0]

        assert row["name"] == "Priya Sharma"
        assert row.get("manual_edit") is True


class TestPlainListLayout:
    def test_a_name_next_to_an_order_id_is_refused(self, tmp_path, monkeypatch):
        api, out = _api(
            tmp_path, monkeypatch, ["16766,348657886798916800"], "list.txt"
        )

        result = api.apply_order_edit(
            "16766", None, "Priya Sharma", None, "348657886798916800", "OK"
        )

        assert result["ok"] is False
        assert "one value per chat" in result["error"]
        with open(out, encoding="utf-8") as fh:
            assert fh.read().strip() == "16766,348657886798916800"

    def test_a_failed_row_becomes_a_name_fallback(self, tmp_path, monkeypatch):
        api, out = _api(tmp_path, monkeypatch, ["16766,FAILED"], "list.txt")

        result = api.apply_order_edit(
            "16766", None, "Priya Sharma", None, "", "FAILED"
        )

        assert result["ok"] is True, result
        with open(out, encoding="utf-8") as fh:
            assert fh.read().strip() == "16766,NAME:Priya Sharma"


class TestRowEditorUi:
    """The static half: markup and wiring that no Python test can execute."""

    @staticmethod
    def _app_js():
        with open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8") as fh:
            return fh.read()

    @staticmethod
    def _index_html():
        with open(os.path.join(ROOT, "ui", "index.html"), encoding="utf-8") as fh:
            return fh.read()

    @staticmethod
    def _css():
        with open(os.path.join(ROOT, "ui", "style.css"), encoding="utf-8") as fh:
            return fh.read()

    def test_the_table_has_a_leading_tick_column_and_a_trailing_actions_column(self):
        html = self._index_html()
        header = html.split("<table class=\"orders-table\">", 1)[1].split("</thead>", 1)[0]
        order = [
            "cell-select", "Internal ID", "Order ID", "Name", "Address",
            "Status", "cell-actions",
        ]
        positions = [header.find(token) for token in order]
        assert all(pos >= 0 for pos in positions), positions
        assert positions == sorted(positions)
        assert 'colspan="7"' in html

    def test_the_actions_cell_opens_the_three_field_editor(self):
        js = self._app_js()
        assert "function makeActionsCell(tr)" in js
        assert "startRowEditor(tr)" in js
        assert "a.save_order_row(rowKey, draft)" in js
        assert "function startRowEditor(tr)" in js
        for field in ("order_id", "name", "address"):
            assert '"' + field + '"' in js

    def test_enter_saves_and_ctrl_enter_saves_the_address(self):
        js = self._app_js()
        assert 'e.key === "Escape"' in js
        assert "const multiline = e.target && e.target.tagName === \"TEXTAREA\"" in js
        assert "multiline && !(e.ctrlKey || e.metaKey)" in js
        assert "function saveRowEditor()" in js

    def test_a_failed_save_keeps_the_draft_and_shows_the_reason(self):
        js = self._app_js()
        assert "function showRowEditorError(panel, message)" in js
        # Only a confirmed ``ok`` closes the editor.
        assert "editing = null;                       // only a confirmed save closes it" in js
        assert "if (!res.ok) {" in js
        assert "setRowEditorBusy(panel, false);" in js

    def test_an_open_editor_survives_a_background_rerender(self):
        js = self._app_js()
        assert "function captureOpenEditor()" in js
        assert "function restoreOpenEditor(draft)" in js
        assert "const draft = captureOpenEditor();" in js
        assert "if (draft) restoreOpenEditor(draft);" in js
        # The live refresh must never rebuild the table under a draft.
        assert "if (editing) return;" in js

    def test_editing_a_row_never_ticks_it(self):
        js = self._app_js()
        assert 'tr.classList.contains("row-editor")' in js
        assert 'e.target.closest("button") || e.target.closest("input")' in js

    def test_the_editor_styles_exist(self):
        css = self._css()
        for selector in (
            ".row-editor-form", ".re-field", ".re-label", ".re-input",
            ".re-actions", ".re-error", ".row-actions", "td.cell-actions",
        ):
            assert selector in css

    def test_name_and_address_have_their_own_inline_editor(self):
        js = self._app_js()
        assert "function fillFieldCell(field, tr)" in js
        assert 'fillFieldCell("name", tr)' in js
        assert 'fillFieldCell("address", tr)' in js
        assert "function startFieldEdit(tr, field)" in js
        assert "function saveFieldEdit()" in js
        assert 'editing.kind === "field"' in js
        assert "a.save_order_row(rowKey, {\n    [field]: input.value,\n  })" in js
        # No blur handler on the editor inputs: a focus change can never eat
        # the draft (the window-level "wake" blur handler is unrelated).
        assert "input.addEventListener(\"blur\"" not in js

    def test_field_editors_have_tick_and_cross_and_keyboard_saving(self):
        js = self._app_js()
        assert 'saveBtn.textContent = "\\u2713"' in js
        assert 'cancelBtn.textContent = "\\u2715"' in js
        assert "e.shiftKey && !(e.ctrlKey || e.metaKey)" in js
        assert "setTimeout(focusInput, 0);" in js
        # Cancel replaces the old <td> — rebuilding a discarded node would
        # leave the ✓/✕ buttons on screen after Escape.
        assert "tr.replaceChild(fillFieldCell(field, tr), cell)" in js

    def test_every_load_path_refuses_to_rebuild_under_an_edit(self):
        js = self._app_js()
        load = js.split("async function loadOrders()", 1)[1].split("}", 1)[0]
        assert "if (editing) return;" in load
        assert "if (editing) return;" in js   # the live timer too

    def test_the_table_is_a_closed_grid_with_wrapping_data_cells(self):
        css = self._css()
        header = css.split(".orders-table thead th {", 1)[1].split("}", 1)[0]
        body = css.split(".orders-table tbody td {", 1)[1].split("}", 1)[0]
        assert "border-right: 1px solid" in header
        assert "border-bottom: 1px solid" in header
        assert "border-right: 1px solid" in body
        assert "border-bottom: 1px solid" in body
        address = css.split("td.cell-address {", 1)[1].split("}", 1)[0]
        assert "white-space: normal" in address
        assert "text-overflow: ellipsis" not in address

    def test_empty_cells_are_clickable_edit_targets(self):
        js = self._app_js()
        # All three cells mark the dash as empty and wire a click on the value.
        assert 'val.classList.add("is-empty")' in js
        assert 'val.title = "Add an Order ID — click to enter one"' in js
        assert '"No " + label + " yet — click to add one"' in js
        assert "val.addEventListener(\"click\", () => {" in js
        # Clicking the blank part of a cell opens the same editor.
        assert "if (e.target === orderTd && !editing)" in js
        assert "if (e.target === td && !editing) startFieldEdit(tr, field);" in js
        # The pencil stays visible (subtly) even on an empty cell.
        assert 'editBtn.classList.add("row-edit-empty")' in js

    def test_cancel_on_an_empty_cell_restores_the_dash(self):
        js = self._app_js()
        field_cancel = js.split("if (editing.kind === \"field\") {", 1)[1]
        assert "tr.replaceChild(fillFieldCell(field, tr), cell)" in field_cancel
        assert "if (cell) fillOrderCell(cell, tr);" in js
        # fillOrderCell / fillFieldCell both render "—" for a blank value.
        assert 'val.textContent = currentId || "—";' in js
        assert 'val.textContent = shown || "—";' in js

    def test_empty_cell_styles_are_scoped_to_the_orders_table(self):
        css = self._css()
        for selector in (
            ".order-val.is-empty", ".field-val.is-empty",
            ".row-edit.row-edit-empty",
        ):
            assert selector in css

    def test_save_buttons_survive_mousedown_blur_click_ordering(self):
        js = self._app_js()
        assert "function bindEditorButton(button, action)" in js
        bind = js.split("function bindEditorButton(button, action) {", 1)[1]
        bind = bind.split("\n}", 1)[0]
        # mousedown must not move focus out of the input before click fires.
        assert 'button.addEventListener("mousedown"' in bind
        assert "e.preventDefault();" in bind
        assert "e.stopPropagation();" in bind
        assert 'button.addEventListener("click"' in bind
        # All three editors use the same hardened wiring.
        assert js.count("bindEditorButton(saveBtn") == 3
        assert "bindEditorButton(cancelBtn" in js
        # The row/checkbox handler cannot swallow the ✓ press.
        assert 'e.target.closest("button") || e.target.closest("input")' in js

    def test_a_blank_save_is_allowed_and_only_real_errors_are_shown(self):
        js = self._app_js()
        save = js.split("async function saveRowEdit()", 1)[1]
        assert 'showError("Enter an order id before saving.")' not in save
        assert "a.save_order_row(rowKey, { order_id: value })" in save
        assert 'showError("The app did not answer — your changes are still here.")' in save
        assert "showError(res.error || \"Could not save this Order ID.\")" in save
        # Every editor carries a visible error node (the panel uses re-error).
        assert js.count('className = "field-edit-error"') == 2
        assert 'error.className = "re-error"' in js

    def test_a_confirmed_save_keeps_the_row_and_the_exact_field_names(self):
        js = self._app_js()
        assert "a.save_order_row(rowKey, { order_id: value })" in js
        assert "a.save_order_row(rowKey, {\n    [field]: input.value,\n  })" in js
        assert "a.save_order_row(rowKey, draft)" in js
        # Only an ok response closes the editor; the table is refreshed after.
        assert "// only a confirmed save closes the editor" in js
        # The table refreshes through the shared server-state paint.
        assert "applyServerOrders(res.orders)" in js


class TestOrderEditDatabase:
    """The SQLite mirror is the store that survives the next reprocess.

    The editor used to write the CSV first and then swallow every DB error at
    debug level: the table said "saved" while a reprocess brought the old scan
    back.  These tests pin the DB-first save, the chain collapse and the
    visible failure when the DB is unavailable.
    """

    def test_editing_the_same_row_twice_keeps_one_original_pin(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [SINGLE])
        original = "348657886798916800"
        middle = "348657886798916801"
        final = "348657886798916802"

        assert api.apply_order_edit(
            "16766", middle, None, None, original, "OK"
        )["ok"] is True
        assert api.apply_order_edit(
            "16766", final, None, None, middle, "OK"
        )["ok"] is True

        mirrors = api._order_edits()
        assert len(mirrors) == 1
        assert mirrors[0][1] == original        # pin_order_id kept the origin
        assert mirrors[0][3] == final           # new_order_id is the latest

        # A reprocess restores the original scan; the override still applies
        # because it is pinned to the original row, not the intermediate one.
        _write(out, [SINGLE])
        again = main_web.Api()
        again.config = dict(api.config)
        row = next(r for r in again.get_orders() if r["internal_id"] == "16766")
        assert row["order_id"] == final
        assert row.get("manual_edit") is True

    def test_a_database_error_fails_the_edit_before_the_file_changes(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        def boom(*args, **kwargs):
            raise main_web.OrderStoreError("database is locked")

        monkeypatch.setattr(api, "_save_order_edit", boom)

        result = api.apply_order_edit(
            "16766", None, "Priya Sharma", None, "348657886798916800", "OK"
        )

        assert result["ok"] is False
        assert "orders database" in result["error"]
        assert "locked" in result["error"]
        # The CSV was not touched: a DB-first save is all-or-nothing.
        assert _rows(out)[0]["name"] == "priya"

    def test_a_correction_reports_a_database_warning(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        def boom(*args, **kwargs):
            raise main_web.OrderStoreError("disk I/O error")

        monkeypatch.setattr(api, "_save_order_edit", boom)

        result = api.apply_correction(
            "16766", "348657886798916899", "348657886798916800"
        )

        # The CSV is already correct; the caller must see the DB problem
        # instead of a silent "saved" that a reprocess will undo.
        assert result["ok"] is True
        assert result["db_error"] == "disk I/O error"
        assert "orders database" in result["warning"]
        assert _rows(out)[0]["order_id"] == "348657886798916899"

    def test_an_unwritable_database_folder_is_a_visible_error(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        def boom(*args, **kwargs):
            raise PermissionError("access is denied")

        monkeypatch.setattr(api, "_connect_order_db", boom)

        result = api.apply_order_edit(
            "16766", None, "Priya Sharma", None,
            "348657886798916800", "OK",
        )

        assert result["ok"] is False
        assert "orders database" in result["error"]
        assert "access is denied" in result["error"]
        assert _rows(out)[0]["name"] == "priya"

    def test_the_busy_timeout_is_explicit(self, tmp_path, monkeypatch):
        api, _ = _api(tmp_path, monkeypatch, [SINGLE])
        api._save_order_edit(
            "16766", "348657886798916800", "OK",
            {"order_id": "348657886798916800", "name": "priya",
             "address": "pune 411001"},
            "OK",
        )

        con = api._connect_order_db(write=False)
        try:
            assert con.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
        finally:
            con.close()

    def test_an_edit_works_when_the_table_shows_a_mirrored_value(
        self, tmp_path, monkeypatch
    ):
        api, out = _api(tmp_path, monkeypatch, [SINGLE])

        # Save a correction, then put the old scan back with its older
        # timestamp: the mirror is now what the Orders table shows, while the
        # file still holds the original order id.
        assert api.apply_correction(
            "16766", "348657886798916899", "348657886798916800"
        )["ok"] is True
        _write(out, [SINGLE])
        shown = next(r for r in api.get_orders() if r["internal_id"] == "16766")
        assert shown["order_id"] == "348657886798916899"
        assert shown.get("manual_edit") is True

        result = api.apply_order_edit(
            "16766", "348657886798916899", "Priya Sharma", None,
            "348657886798916899", "OK",
        )

        assert result["ok"] is True, result
        row = _rows(out)[0]
        assert row["order_id"] == "348657886798916899"
        assert row["name"] == "Priya Sharma"

    def test_a_locked_database_is_logged_not_silently_dropped(
        self, tmp_path, monkeypatch
    ):
        import main_web

        api, _ = _api(tmp_path, monkeypatch, [SINGLE])
        # Create the DB first, then make every connection attempt fail.
        api._save_order_edit(
            "16766", "348657886798916800", "OK",
            {"order_id": "348657886798916800", "name": "priya",
             "address": "pune 411001"},
            "OK",
        )

        def boom(*args, **kwargs):
            raise main_web.sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(api, "_connect_order_db", boom)
        records = []
        monkeypatch.setattr(
            api.logger, "warning",
            lambda msg, *args: records.append(msg % args if args else msg),
        )

        assert api._order_edits() == []
        assert any("order_edits_read_failed" in line for line in records)
        assert any("database is locked" in line for line in records)
