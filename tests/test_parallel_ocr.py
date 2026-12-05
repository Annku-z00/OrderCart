"""
tests/test_parallel_ocr.py
==========================

Tests for the per-chat OCR thread pool (``processing.ocr_workers``).

A chat's pictures are downloaded in parallel already; the OCR round-trips to
Google Lens are the remaining serial cost.  These tests pin:

  * the pictures of one chat really are read concurrently (and ``1`` worker
    keeps the old serial behaviour),
  * the results keep the original message order, so first-seen order and
    de-duplication do not change,
  * the enlarged-header (focus) pass is parallel too,
  * one failing picture does not lose the others,
  * the OCR cache and the Lens HTTP session are safe under concurrency.

Everything is mocked — no network, no OCR, no OpenCV.
"""

from __future__ import annotations

import json
import os
import threading
import time

from core.orchestrator import STATUS_PARTIAL, Orchestrator
from ocr.cache import OCRCache
from ocr.lens import LensClient
from tests.test_multi_order import build_orch
from tests.test_phase3 import (
    CONFIG,
    FakeAPI,
    FakeOCR,
    FakeOCRResult,
    RecordingWriter,
    build_orchestrator,
    make_message,
)

IDS = [
    "342022570640639291",
    "342022570640639292",
    "342022570640639293",
    "342022570640639294",
]


class SlowOCR(FakeOCR):
    """FakeOCR that sleeps per read and records how many reads overlap."""

    def __init__(self, texts=None, delay=0.15, fail_names=()):
        super().__init__(texts)
        self.delay = float(delay)
        self.fail_names = set(fail_names)
        self._lock = threading.Lock()
        self.current = 0
        self.max_concurrent = 0
        self.focus_calls = 0
        self.focus_current = 0
        self.focus_max_concurrent = 0

    def run_on_file(self, path, upscale_factor=1):
        with self._lock:
            self.current += 1
            self.max_concurrent = max(self.max_concurrent, self.current)
        try:
            time.sleep(self.delay)
            if os.path.basename(path) in self.fail_names:
                result = FakeOCRResult("")
                result.error = "simulated OCR failure"
                return result
            return super().run_on_file(path, upscale_factor)
        finally:
            with self._lock:
                self.current -= 1

    def run_focused_on_file(self, path, upscale_factor=1):
        with self._lock:
            self.focus_calls += 1
            self.focus_current += 1
            self.focus_max_concurrent = max(
                self.focus_max_concurrent, self.focus_current
            )
        try:
            time.sleep(self.delay)
            return FakeOCRResult("Order ID: 9999888877776666")
        finally:
            with self._lock:
                self.focus_current -= 1


def _chat_with_images(internal_id: str, ids, text: bytes = b""):
    """A fake API whose chat holds one image per entry of ``ids``."""
    messages = [make_message(f"p{i}", image=True) for i in range(len(ids))]
    media = {
        f"p{i}": (f"Order ID: {ids[i]}".encode() if ids[i] else text)
        for i in range(len(ids))
    }
    return FakeAPI(
        chats={internal_id: {"id": f"c{internal_id}", "name": internal_id}},
        messages={f"c{internal_id}": messages},
        media=media,
    )


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------
class TestParallelReads:
    def test_default_worker_count_is_four(self, tmp_path):
        orch = build_orchestrator(tmp_path, FakeAPI(), SlowOCR(), RecordingWriter())
        assert orch.ocr_workers == 4

    def test_images_are_read_concurrently(self, tmp_path):
        api = _chat_with_images("21001", IDS)
        ocr = SlowOCR(delay=0.2)
        orch = build_orchestrator(tmp_path, api, ocr, RecordingWriter())

        summary = orch.run(21001, 21001)

        assert summary.ok == 1
        # 4 images on the 4-worker default pool: they overlap, and never more
        # than the pool size at once.
        assert 2 <= ocr.max_concurrent <= 4

    def test_one_worker_stays_serial(self, tmp_path):
        config = {
            **CONFIG,
            "processing": {**CONFIG["processing"], "ocr_workers": 1},
        }
        api = _chat_with_images("21002", IDS)
        ocr = SlowOCR(delay=0.1)
        orch = build_orchestrator(tmp_path, api, ocr, RecordingWriter(), config=config)

        orch.run(21002, 21002)

        assert ocr.max_concurrent == 1

    def test_helper_preserves_input_order(self, tmp_path):
        paths = []
        expected = []
        for i, text in enumerate(f"Order ID: {oid}" for oid in IDS):
            path = tmp_path / f"img{i}.jpg"
            path.write_text(text, encoding="utf-8")
            paths.append(str(path))
            expected.append(text)

        orch = build_orchestrator(tmp_path, FakeAPI(), SlowOCR(delay=0.05),
                                  RecordingWriter())
        results = orch._ocr_images_parallel(paths)

        assert [text for _, text, _ in results] == expected
        assert [path for path, _, _ in results] == paths

    def test_pipeline_keeps_message_order(self, tmp_path):
        api = _chat_with_images("21003", IDS)
        writer = RecordingWriter()
        orch = build_orch(tmp_path, api, SlowOCR(delay=0.1), writer)

        summary = orch.run(21003, 21003)

        assert summary.ok == 1
        assert writer.rows[0][1]["order_ids"] == [oid[-6:] for oid in IDS]


# ---------------------------------------------------------------------------
# Focus pass
# ---------------------------------------------------------------------------
class TestParallelFocusPass:
    def test_focus_pass_is_parallel(self, tmp_path):
        # No full-page text carries an order id, so every image needs the
        # enlarged-header pass.  The order-screen marker is what lets the
        # config-gated focus pass run on these reads.
        api = _chat_with_images(
            "21004", [None, None, None], text=b"Thank you for shopping with us!"
        )
        ocr = SlowOCR(delay=0.2)
        writer = RecordingWriter()
        orch = build_orchestrator(tmp_path, api, ocr, writer)

        summary = orch.run(21004, 21004)

        assert summary.ok == 1
        assert ocr.focus_calls == 3
        assert 2 <= ocr.focus_max_concurrent <= 3
        # The focus read supplied the order id for every picture.
        assert writer.rows[0][1]["order_ids"] == ["776666"]


# ---------------------------------------------------------------------------
# Failure isolation
# ---------------------------------------------------------------------------
class TestFailureIsolation:
    def test_one_ocr_failure_does_not_break_the_others(self, tmp_path):
        api = _chat_with_images("21005", IDS)
        ocr = SlowOCR(delay=0.05, fail_names={"p1.img"})
        writer = RecordingWriter()
        orch = build_orch(tmp_path, api, ocr, writer)

        result = orch.process_one(21005)

        assert result.status == STATUS_PARTIAL
        # The readable neighbours survive; the failed one is not a row.
        assert writer.rows[0][1]["order_ids"] == [
            IDS[0][-6:], IDS[2][-6:], IDS[3][-6:]
        ]
        assert orch.state.is_processed(21005) is False


# ---------------------------------------------------------------------------
# Shared-state safety
# ---------------------------------------------------------------------------
class TestSharedStateSafety:
    def test_ocr_cache_same_key_concurrent_puts(self, tmp_path):
        cache = OCRCache(str(tmp_path / "cache"))
        texts = [f"text-{n}" for n in range(16)]

        def worker(n):
            cache.put("shared-digest", "full", {"upscale": 1}, texts[n])

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # The shared ``.tmp`` + rename must have left one complete entry.
        path = cache._path(cache.key("shared-digest", "full", {"upscale": 1}))
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        assert data["text"] in texts
        assert cache.get("shared-digest", "full", {"upscale": 1}) == data["text"]
        assert not os.path.exists(path + ".tmp")

    def test_lens_client_uses_one_session_per_thread(self):
        client = LensClient()
        sessions = []
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait()
            sessions.append(client.session)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        try:
            assert len({id(session) for session in sessions}) == 4
        finally:
            client.close()

    def test_injected_lens_session_is_shared(self):
        """The tests inject ``_session``; that path must keep working."""
        client = LensClient()
        fake = object()
        client._session = fake
        try:
            assert client.session is fake
        finally:
            client.close()


if __name__ == "__main__":  # pragma: no cover
    import pytest

    pytest.main([__file__, "-v"])
