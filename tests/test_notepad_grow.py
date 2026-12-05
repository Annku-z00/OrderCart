"""Tests for ``NotepadWriter(add_missing_lines=True)``.

The seller's master list is one internal chat id per line, read top to bottom
in id order::

    16773<TAB>348493989885314
    16774
    16775<TAB>348551276261213248

A chat that yielded nothing keeps its internal id with a **blank** value, and
an id the list does not carry yet is inserted at its numeric place - never
glued to the bottom of the file.  ``add_missing_lines`` is off by default, so
the older "the list is authoritative" rule still holds for anyone who wants
it.
"""

from __future__ import annotations

import logging

from output.writer import NotepadWriter


def _read(path) -> list[str]:
    with open(path, "r", encoding="utf-8") as fh:
        return [line.rstrip("\n") for line in fh]


def test_missing_id_is_inserted_in_numeric_order(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16773\n16775\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    writer.write_result(16774, {"type": "OK", "order_id": "348537632420348"})

    assert _read(path) == [
        "16773",
        "16774\t348537632420348",
        "16775",
    ]


def test_missing_id_that_sorts_last_is_appended(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16773\n16774\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    writer.write_result(16775, {"type": "OK", "order_id": "348551276261213248"})

    assert _read(path) == [
        "16773",
        "16774",
        "16775\t348551276261213248",
    ]


def test_missing_id_that_sorts_first_goes_on_top(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16774\n16775\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    writer.write_result(16773, {"type": "OK", "order_id": "348493989885314"})

    assert _read(path) == [
        "16773\t348493989885314",
        "16774",
        "16775",
    ]


def test_ensure_line_writes_a_bare_id_for_a_chat_with_nothing(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16773\n16775\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    assert writer.ensure_line(16774) is True

    assert _read(path) == ["16773", "16774", "16775"]


def test_ensure_line_is_idempotent(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16773\n16774\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    assert writer.ensure_line(16774) is False

    assert _read(path) == ["16773", "16774"]


def test_ensure_line_never_touches_an_existing_value(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16774\t348537632420348\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    assert writer.ensure_line(16774) is False

    assert _read(path) == ["16774\t348537632420348"]


def test_ensure_line_does_nothing_without_the_flag(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16773\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill")
    assert writer.ensure_line(16774) is False

    assert _read(path) == ["16773"]


def test_ensure_line_does_nothing_in_append_mode(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16773\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="append", add_missing_lines=True)
    assert writer.ensure_line(16774) is False

    assert _read(path) == ["16773"]


def test_a_failed_chat_keeps_its_line_blank(tmp_path):
    """A chat that yields nothing still owns its id line, with no value."""
    path = tmp_path / "list.txt"
    path.write_text("16773\n16775\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    writer.ensure_line(16774)
    writer.write_result(16774, {"type": "FAILED"})

    assert _read(path) == ["16773", "16774", "16775"]


def test_add_missing_lines_does_not_warn_about_the_missing_line(tmp_path, caplog):
    path = tmp_path / "list.txt"
    path.write_text("16773\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    with caplog.at_level(logging.WARNING, logger="output.writer"):
        writer.write_result(16774, {"type": "OK", "order_id": "348537632420348"})

    assert "event=notepad_line_missing" not in caplog.text


def test_the_default_writer_still_refuses_to_grow_the_list(tmp_path, caplog):
    """Without the flag the older rule stands: report, never add."""
    path = tmp_path / "list.txt"
    path.write_text("16773\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill")
    with caplog.at_level(logging.WARNING, logger="output.writer"):
        writer.write_result(16774, {"type": "OK", "order_id": "348537632420348"})

    assert _read(path) == ["16773"]
    assert "event=notepad_line_missing" in caplog.text


def test_existing_values_survive_a_growing_run(tmp_path):
    """Filling the gaps never rewrites a value that is already there."""
    path = tmp_path / "list.txt"
    path.write_text(
        "16773\t348493989885314\n16775\t348551276261213248\n",
        encoding="utf-8",
    )

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    writer.write_result(16773, {"type": "OK", "order_id": "348493989885314"})
    writer.write_result(16774, {"type": "OK", "order_id": "348537632420348"})
    writer.ensure_line(16776)

    assert _read(path) == [
        "16773\t348493989885314",
        "16774\t348537632420348",
        "16775\t348551276261213248",
        "16776",
    ]


def test_a_name_fallback_still_goes_on_its_own_line(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("16773\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="fill", add_missing_lines=True)
    writer.write_result(16774, {"type": "NAME", "name": "Priya Sharma"})

    assert _read(path) == ["16773", "16774\tPriya Sharma"]
