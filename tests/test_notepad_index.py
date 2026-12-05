"""Tests for the positional (``index``) master-list layout.

The seller's list is indexed by **line number**: line 16766 carries internal
chat 16766, so the file is blank-padded up to the id and each line holds the
value only - never the id, because the position already says which chat it
belongs to::

     1                      (blank padding)
     2                      (blank padding)
     3    3420026566347011
     4                      (chat yielded nothing)
     5    342343834138346752
"""

from __future__ import annotations

import threading
import time

from output.writer import NotepadWriter


def _read(path) -> list[str]:
    with open(path, "r", encoding="utf-8") as fh:
        return [line.rstrip("\n") for line in fh]


def test_the_value_lands_on_the_line_of_its_internal_id(tmp_path):
    path = tmp_path / "list.txt"

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(3, {"type": "OK", "order_id": "3420026566347011"})

    assert _read(path) == ["", "", "3420026566347011"]


def test_the_file_is_padded_so_line_n_is_chat_n(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("first\nsecond\nthird\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(6, {"type": "OK", "order_id": "3420026566347011"})

    assert _read(path) == [
        "first",
        "second",
        "third",
        "",
        "",
        "3420026566347011",
    ]


def test_a_chat_with_nothing_keeps_its_line_blank(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(4, {"type": "FAILED"})

    # The line exists (the file was padded to it) and carries nothing.
    assert _read(path) == ["", "", "", ""]


def test_ensure_line_pads_for_a_gap(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="index")
    assert writer.ensure_line(5) is True
    assert writer.ensure_line(5) is False

    assert _read(path) == ["", "", "", "", ""]


def test_a_positional_list_always_has_its_line(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="index")
    assert writer.has_line(9999) is True


def test_the_id_is_never_written_on_the_line(tmp_path):
    path = tmp_path / "list.txt"

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(3, {"type": "OK", "order_id": "3420026566347011"})

    assert _read(path)[2] == "3420026566347011"
    assert all("\t" not in line for line in _read(path))


def test_writing_twice_does_not_duplicate_the_value(tmp_path):
    path = tmp_path / "list.txt"

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(3, {"type": "OK", "order_id": "3420026566347011"})
    writer.write_result(3, {"type": "OK", "order_id": "3420026566347011"})

    assert _read(path) == ["", "", "3420026566347011"]


def test_a_name_does_not_overwrite_a_real_id(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("\n\n3420026566347011\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(3, {"type": "NAME", "name": "Priya Sharma"})

    assert _read(path)[2] == "3420026566347011"


def test_a_real_id_replaces_a_name(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("\n\nPriya Sharma\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(3, {"type": "OK", "order_id": "3420026566347011"})

    assert _read(path)[2] == "3420026566347011"


def test_an_address_fills_a_blank_line(tmp_path):
    path = tmp_path / "list.txt"

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(2, {"type": "ADDR", "address": "12 MG Road, Pune"})

    assert _read(path) == ["", "12 MG Road, Pune"]


def test_a_non_numeric_id_is_ignored(tmp_path):
    path = tmp_path / "list.txt"

    writer = NotepadWriter(str(path), mode="index")
    assert writer.write_result("abc", {"type": "OK", "order_id": "3420"}) == ""
    assert writer.ensure_line("abc") is False

    assert not path.exists()


def test_a_big_id_pads_the_file_to_that_line(tmp_path):
    """The seller's numbering starts at 16766, not at 1."""
    path = tmp_path / "15-10-2026.txt"

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(16766, {"type": "OK", "order_id": "348657886798916800"})

    lines = _read(path)
    assert len(lines) == 16766
    assert lines[16765] == "348657886798916800"
    assert lines[:16765] == [""] * 16765


def test_multi_order_notice_still_fires(tmp_path):
    """A multi-order chat keeps its review flag; only the layout changed."""
    path = tmp_path / "list.txt"

    writer = NotepadWriter(str(path), mode="index")
    writer.write_result(
        2,
        {
            "type": "OK",
            "order_rows": [
                {"value": "348657886798916800", "name": "Priya"},
                {"value": "348676956765407104", "name": "Ravi"},
            ],
        },
    )

    assert writer.last_notice_kind == "MULTI: names differ"
    assert _read(path) == ["", "Priya"]


def test_two_writers_on_one_path_never_lose_each_others_rows(tmp_path, monkeypatch):
    """A stale read from one instance must not wipe another instance's row.

    Manual corrections build a fresh NotepadWriter while the orchestrator
    still holds another one on the same file.  Both do read-modify-write, so
    an interleaving without a shared per-path lock drops a chat's value.
    """
    path = str(tmp_path / "list.txt")
    first = NotepadWriter(path, mode="index")
    second = NotepadWriter(path, mode="index")

    original_read = NotepadWriter._read_raw_lines
    original_write = NotepadWriter.write_result
    second_entered = threading.Event()
    first_snapshot_taken = threading.Event()

    def stalled_read(self):
        lines = original_read(self)
        if self is first and not first_snapshot_taken.is_set():
            # First takes its snapshot, then lets the other writer run before
            # it commits - the exact interleaving that loses a row unlocked.
            first_snapshot_taken.set()
            assert second_entered.wait(3), "the second writer never started"
            time.sleep(0.05)
        return lines

    def watched_write(self, *args, **kwargs):
        if self is second:
            second_entered.set()
        return original_write(self, *args, **kwargs)

    monkeypatch.setattr(NotepadWriter, "_read_raw_lines", stalled_read)
    monkeypatch.setattr(NotepadWriter, "write_result", watched_write)

    errors = []

    def run(writer, chat_id):
        try:
            writer.write_result(chat_id, {"type": "OK", "order_id": str(chat_id) * 3})
        except Exception as exc:  # a thread must not swallow its failure
            errors.append(exc)

    a = threading.Thread(target=run, args=(first, 3))
    b = threading.Thread(target=run, args=(second, 5))
    a.start()
    b.start()
    a.join(5)
    b.join(5)

    assert not errors
    assert not a.is_alive() and not b.is_alive()
    assert _read(path) == ["", "", "333", "", "555"]


def test_a_bogus_huge_id_is_refused_without_touching_the_file(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("1\tfirst\n", encoding="utf-8")

    writer = NotepadWriter(str(path), mode="index")
    value = writer.write_result(
        9_999_999, {"type": "OK", "order_id": "3420026566347011"}
    )

    assert value == ""
    assert open(path, encoding="utf-8").read() == "1\tfirst\n"
