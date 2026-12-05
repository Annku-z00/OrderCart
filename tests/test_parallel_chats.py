"""
tests/test_parallel_chats.py
============================

Tests for the batch-level chat pool (``processing.chat_workers``).

Level 1 parallelised the OCR of several pictures inside *one* chat.  This
level overlaps whole chats: while one chat waits for WAHA / Lens, another one
is already downloading or reading its screenshots.

The invariants that must survive:

  * a chat's output row (or rows) is written before its state is marked, and
    the two never interleave with another chat's pair,
  * the run summary is only mutated on the run thread,
  * the run counters are not lost when workers finish together,
  * stop / abort still stop submitting new chats,
  * the global Lens budget (``ocr_workers``) is not multiplied by the chat
    pool.

Everything is mocked — no network, no OCR, no OpenCV.
"""

from __future__ import annotations

import copy
import threading
import time

from core.orchestrator import (
    STATUS_FAILED,
    Orchestrator,
    RunControl,
)
from extractor.rules import Rules
from frameflow_config import DEFAULTS, validate_config
from output.writer import NotepadWriter
from state.state import StateStore
from tests.test_phase3 import (
    CONFIG,
    FakeAPI,
    FakeOCR,
    RecordingWriter,
    build_orchestrator,
    make_message,
)
from tests.test_parallel_ocr import SlowOCR
from whatsapp.api_client import WhatsAppAPIError


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class SlowAPI(FakeAPI):
    """FakeAPI that sleeps in ``get_messages`` and records how many overlap."""

    def __init__(self, delay: float = 0.0, **kwargs):
        super().__init__(**kwargs)
        self.delay = float(delay)
        self._lock = threading.Lock()
        self.current = 0
        self.max_concurrent = 0
        self.started: list[str] = []

    def get_messages(self, chat_id: str, limit: int = 10):
        with self._lock:
            self.current += 1
            self.max_concurrent = max(self.max_concurrent, self.current)
            self.started.append(chat_id)
        try:
            if self.delay:
                time.sleep(self.delay)
            return super().get_messages(chat_id, limit)
        finally:
            with self._lock:
                self.current -= 1


class GuardedWriter(RecordingWriter):
    """RecordingWriter that fails the test if two writes overlap."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._inside = 0
        self.max_concurrent = 0

    def write_result(self, internal_id, result, **kwargs):
        with self._lock:
            self._inside += 1
            self.max_concurrent = max(self.max_concurrent, self._inside)
        try:
            # Widen the race window so a missing write lock is caught.
            time.sleep(0.02)
            return super().write_result(internal_id, result, **kwargs)
        finally:
            with self._lock:
                self._inside -= 1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _config(workers: int = 3, ocr_workers: int = 2) -> dict:
    return {
        **CONFIG,
        "processing": {
            **CONFIG["processing"],
            "chat_workers": workers,
            "ocr_workers": ocr_workers,
        },
    }


def _build(
    tmp_path,
    api,
    ocr,
    writer=None,
    control=None,
    *,
    workers: int = 3,
    ocr_workers: int = 2,
    max_consecutive_errors: int = 5,
) -> Orchestrator:
    config = _config(workers=workers, ocr_workers=ocr_workers)
    return Orchestrator(
        api_client=api,
        ocr_engine=ocr,
        writer=writer if writer is not None else RecordingWriter(),
        state=StateStore(str(tmp_path / "state.db")),
        rules=Rules.from_config(config),
        config=config,
        assets_dir=str(tmp_path / "assets"),
        logs_dir=str(tmp_path / "logs"),
        review_dir=str(tmp_path / "review"),
        failed_dir=str(tmp_path / "failed"),
        control=control,
        max_consecutive_errors=max_consecutive_errors,
    )


def _text_api(ids, delay: float = 0.0, start: int = 9000):
    """One plain-text order per chat; returns ``(api, expected_last6)``."""
    chats = {}
    messages = {}
    expected = {}
    for offset, internal_id in enumerate(ids):
        order_id = f"34202257064{start + offset:05d}"
        expected[int(internal_id)] = order_id[-6:]
        chats[str(internal_id)] = {
            "id": f"c{internal_id}",
            "name": str(internal_id),
        }
        messages[f"c{internal_id}"] = [
            make_message(f"t{internal_id}", text=f"Order ID {order_id}")
        ]
    return SlowAPI(chats=chats, messages=messages, delay=delay), expected


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------
class TestParallelChats:
    def test_default_is_four_workers(self, tmp_path):
        """The shipped default scans four chats at once (the media wait dominates)."""
        orch = build_orchestrator(tmp_path, FakeAPI(), FakeOCR(), RecordingWriter())
        assert orch.chat_workers == 4

    def test_chats_are_scanned_concurrently(self, tmp_path):
        ids = [22001, 22002, 22003, 22004]
        api, _ = _text_api(ids, delay=0.15)
        orch = _build(tmp_path, api, FakeOCR(), RecordingWriter(), workers=3)

        summary = orch.run(ids[0], ids[-1])

        assert summary.ok == 4
        assert summary.processed == 4
        # The first wave really overlapped on the fake network.
        assert api.max_concurrent >= 2
        assert len(api.started) == 4

    def test_writer_is_serialised(self, tmp_path):
        """Two chats must never be inside ``write_result`` together."""
        ids = list(range(22101, 22107))
        api, _ = _text_api(ids, delay=0.02)
        writer = GuardedWriter()
        orch = _build(tmp_path, api, FakeOCR(), writer, workers=3)

        summary = orch.run(ids[0], ids[-1])

        assert summary.ok == 6
        assert writer.max_concurrent == 1
        assert sorted(row[0] for row in writer.rows) == ids
        assert all(orch.state.is_processed(internal_id) for internal_id in ids)

    def test_progress_counts_finished_chats(self, tmp_path):
        ids = [22151, 22152, 22153, 22154]
        api, _ = _text_api(ids)
        seen = []
        orch = _build(tmp_path, api, FakeOCR(), RecordingWriter(), workers=3)
        orch.progress_callback = lambda result, index, total: seen.append(
            (index, total, result.internal_id)
        )

        orch.run(ids[0], ids[-1])

        assert [index for index, _total, _id in seen] == [1, 2, 3, 4]
        assert {total for _index, total, _id in seen} == {4}
        assert {internal_id for _index, _total, internal_id in seen} == set(ids)

    def test_dry_run_writes_nothing(self, tmp_path):
        ids = [22161, 22162, 22163]
        api, _ = _text_api(ids)
        writer = RecordingWriter()
        orch = _build(tmp_path, api, FakeOCR(), writer, workers=3)

        summary = orch.run(ids[0], ids[-1], dry_run=True)

        assert summary.dry_run is True
        assert summary.ok == 3
        assert writer.rows == []
        assert not any(orch.state.is_processed(internal_id) for internal_id in ids)


# ---------------------------------------------------------------------------
# The resume contract
# ---------------------------------------------------------------------------
class TestResumeContract:
    def test_a_failed_write_is_never_marked_processed(self, tmp_path):
        ids = [22201, 22202, 22203]
        api, _ = _text_api(ids)
        writer = RecordingWriter(fail_on=22202)
        orch = _build(tmp_path, api, FakeOCR(), writer, workers=2)

        summary = orch.run(ids[0], ids[-1])

        assert summary.processed == 3
        assert orch.state.is_processed(22201) is True
        assert orch.state.is_processed(22202) is False
        assert orch.state.is_processed(22203) is True

        failed = next(r for r in summary.results if r.internal_id == 22202)
        assert failed.status == STATUS_FAILED
        assert "write failed" in (failed.error or "")

    def test_missing_chats_still_get_their_notepad_line(self, tmp_path):
        """A gap in the run must not lose its line when chats run in parallel."""
        ids = [22251, 22252, 22253]
        api, expected = _text_api([22251, 22253])
        path = tmp_path / "master.txt"
        NotepadWriter(str(path), mode="index")  # create/pad only on write
        writer = NotepadWriter(str(path), mode="index")
        orch = _build(tmp_path, api, FakeOCR(), writer, workers=3)

        summary = orch.run(ids[0], ids[-1])

        lines = path.read_text(encoding="utf-8").splitlines()
        assert summary.missing == 1
        assert len(lines) == 22253
        # Line N is chat N; the missing chat's line stays empty.
        assert lines[22250] == expected[22251]
        assert lines[22251] == ""
        assert lines[22252] == expected[22253]


# ---------------------------------------------------------------------------
# Counters and the global OCR budget
# ---------------------------------------------------------------------------
class TestSharedBudgets:
    def test_counters_are_not_lost(self, tmp_path):
        ids = [22301, 22302, 22303, 22304, 22305]
        chats = {
            str(internal_id): {
                "id": f"c{internal_id}",
                "name": str(internal_id),
            }
            for internal_id in ids
        }
        messages = {
            f"c{internal_id}": [
                make_message(f"m{internal_id}", image=True, from_me=True)
            ]
            for internal_id in ids
        }
        api = SlowAPI(chats=chats, messages=messages, delay=0.02)
        orch = _build(tmp_path, api, FakeOCR(), RecordingWriter(), workers=4)

        orch.run(ids[0], ids[-1])

        # One outgoing picture per chat, counted from four worker threads.
        assert orch.outgoing_images_skipped == 5

    def test_chat_workers_do_not_multiply_lens_calls(self, tmp_path):
        """3 chats x 2 pictures must still use at most ``ocr_workers`` Lens slots."""
        ids = [22401, 22402, 22403]
        chats = {}
        messages = {}
        media = {}
        for offset, internal_id in enumerate(ids):
            chats[str(internal_id)] = {
                "id": f"c{internal_id}",
                "name": str(internal_id),
            }
            image_messages = []
            for picture in range(2):
                message_id = f"p{internal_id}_{picture}"
                image_messages.append(make_message(message_id, image=True))
                media[message_id] = (
                    f"Order ID: 34202257064{offset}{picture}0000".encode()
                )
            messages[f"c{internal_id}"] = image_messages

        ocr = SlowOCR(delay=0.1)
        api = SlowAPI(chats=chats, messages=messages, media=media, delay=0.01)
        orch = _build(
            tmp_path, api, ocr, RecordingWriter(), workers=3, ocr_workers=2
        )

        summary = orch.run(ids[0], ids[-1])

        assert summary.ok == 3
        # The global semaphore is shared by all three chat pools.
        assert ocr.max_concurrent == 2


# ---------------------------------------------------------------------------
# Stop / abort
# ---------------------------------------------------------------------------
class TestRunControl:
    def test_stop_stops_submitting_new_chats(self, tmp_path):
        ids = list(range(22501, 22506))
        api, _ = _text_api(ids, delay=0.1)
        control = RunControl()
        orch = _build(
            tmp_path, api, FakeOCR(), RecordingWriter(), control=control, workers=2
        )
        orch.progress_callback = lambda result, index, total: control.request_stop()

        summary = orch.run(ids[0], ids[-1])

        assert summary.stopped is True
        # At most the two chats already in flight when the first one finished.
        assert summary.processed <= 2
        assert len(api.started) <= 2

    def test_consecutive_errors_abort_the_parallel_run(self, tmp_path):
        ids = list(range(22601, 22607))
        chats = {
            str(internal_id): {
                "id": f"c{internal_id}",
                "name": str(internal_id),
            }
            for internal_id in ids
        }
        api = SlowAPI(chats=chats, messages={}, delay=0.01)
        api.raise_for = {
            str(internal_id): WhatsAppAPIError("simulated API outage")
            for internal_id in ids
        }
        orch = _build(
            tmp_path,
            api,
            FakeOCR(),
            RecordingWriter(),
            workers=2,
            max_consecutive_errors=2,
        )

        summary = orch.run(ids[0], ids[-1])

        assert summary.stopped is True
        assert 2 <= summary.errors <= 3
        assert summary.processed == summary.errors
        assert summary.processed < len(ids)


# ---------------------------------------------------------------------------
# Real Notepad layout
# ---------------------------------------------------------------------------
def test_notepad_index_stays_correct_with_parallel_chats(tmp_path):
    """The shipped ``index`` layout is id-addressed; parallel writes must not corrupt it."""
    ids = [71, 72, 73, 74]
    api, expected = _text_api(ids)
    path = tmp_path / "master.txt"
    writer = NotepadWriter(str(path), mode="index")
    orch = _build(tmp_path, api, FakeOCR(), writer, workers=3)

    summary = orch.run(ids[0], ids[-1])

    lines = path.read_text(encoding="utf-8").splitlines()
    assert summary.ok == 4
    assert len(lines) == 74
    assert lines[70] == expected[71]
    assert lines[71] == expected[72]
    assert lines[72] == expected[73]
    assert lines[73] == expected[74]
    assert lines[0] == ""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def test_config_validation_rejects_bad_chat_workers():
    config = copy.deepcopy(DEFAULTS)

    config["processing"]["chat_workers"] = 0
    assert any(
        "processing.chat_workers" in problem for problem in validate_config(config)
    )

    config["processing"]["chat_workers"] = "many"
    assert any(
        "processing.chat_workers" in problem for problem in validate_config(config)
    )

    config["processing"]["chat_workers"] = 3
    assert not any(
        "processing.chat_workers" in problem for problem in validate_config(config)
    )


def test_config_validation_checks_local_ocr_bounds():
    config = copy.deepcopy(DEFAULTS)

    # Shipped defaults are valid.
    assert not any(
        "win_ocr" in problem for problem in validate_config(config)
    )

    config["ocr"]["win_ocr_min_digits"] = 0
    assert any(
        "ocr.win_ocr_min_digits" in problem
        for problem in validate_config(config)
    )

    config["ocr"]["win_ocr_min_digits"] = 10
    config["ocr"]["win_ocr_max_digits"] = 8
    assert any(
        "ocr.win_ocr_max_digits" in problem
        for problem in validate_config(config)
    )

    config["ocr"]["win_ocr_min_digits"] = 6
    config["ocr"]["win_ocr_max_digits"] = 18
    assert not any(
        "win_ocr" in problem for problem in validate_config(config)
    )
