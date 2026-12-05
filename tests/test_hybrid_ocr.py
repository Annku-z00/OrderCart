"""
tests/test_hybrid_ocr.py
========================

The guarded local-first OCR pipeline: ``Windows.Media.Ocr`` first, the strict
benchmark-verified guard, then the unchanged Google Lens path as fallback.

Nothing in this suite talks to WinRT, Lens or the network for real.  A fake
PyWinRT projection exercises the stream/bitmap lifecycle, a fake Lens client
proves the fallback still runs, and a fake OCR result proves the run counters.
"""

from __future__ import annotations

import threading
import types
from types import SimpleNamespace

import numpy as np
import pytest

from core.orchestrator import Orchestrator
from extractor.rules import Rules
from ocr import engine as engine_mod
from ocr import win_ocr
from ocr.engine import OCREngine, build_engine
from tests.test_phase3 import (
    CONFIG,
    FakeAPI,
    FakeOCR,
    FakeOCRResult,
    build_orchestrator,
    make_message,
)

ANCHOR = "Delivery Address"
FULL_ID = "358282553322587456"


@pytest.fixture(autouse=True)
def fresh_win_ocr_state():
    """Availability is process-cached in production; not between tests."""
    win_ocr.reset_cache()
    yield
    win_ocr.reset_cache()


# ---------------------------------------------------------------------------
# Fake PyWinRT surface
# ---------------------------------------------------------------------------
class FakeWinRT:
    """Minimal async projection with observable close() calls."""

    def __init__(self, text: str = "", fail: bool = False) -> None:
        self.text = text
        self.fail = fail
        self.log: list[str] = []
        self.streams: list[FakeWinRT.Stream] = []
        self.bitmaps: list[FakeWinRT.Bitmap] = []
        self.engines: dict[int, FakeWinRT.Engine] = {}
        self.lock = threading.Lock()
        self.barrier: threading.Barrier | None = None
        outer = self

        class Stream:
            def __init__(self) -> None:
                self.closed = 0

            def close(self) -> None:
                self.closed += 1
                outer.log.append("stream.close")

        class Bitmap:
            def __init__(self) -> None:
                self.closed = 0

            def close(self) -> None:
                self.closed += 1
                outer.log.append("bitmap.close")

        class Decoder:
            @staticmethod
            async def create_async(stream):
                return Decoder()

            async def get_software_bitmap_async(self):
                bitmap = Bitmap()
                outer.bitmaps.append(bitmap)
                return bitmap

        class StorageFile:
            @staticmethod
            async def get_file_from_path_async(path):
                return StorageFile()

            async def open_async(self, mode=None):
                stream = Stream()
                outer.streams.append(stream)
                return stream

        class Engine:
            async def recognize_async(self, bitmap):
                with outer.lock:
                    outer.engines[threading.get_ident()] = self
                if outer.barrier is not None:
                    outer.barrier.wait(timeout=10)
                if outer.fail:
                    raise RuntimeError("simulated WinRT failure")
                return SimpleNamespace(
                    lines=[SimpleNamespace(text=line) for line in outer.text.split("\n")]
                )

        class OcrEngine:
            available_recognizer_languages = [
                SimpleNamespace(language_tag="en-GB"),
                SimpleNamespace(language_tag="en-US"),
            ]

            @staticmethod
            def try_create_from_language(language):
                return Engine()

        self.Stream = Stream
        self.Bitmap = Bitmap
        self.StorageFile = StorageFile
        self.BitmapDecoder = Decoder
        self.OcrEngine = OcrEngine
        self.Language = lambda tag: SimpleNamespace(language_tag=tag)
        self.FileAccessMode = SimpleNamespace(READ="read")
        self.ApartmentType = SimpleNamespace(MULTI_THREADED=0)
        self.init_apartment = lambda *_args: None


def install_fake_winrt(monkeypatch, api) -> None:
    monkeypatch.setattr(win_ocr, "_load_winrt", lambda: api)


def fake_lens(monkeypatch, text: str) -> list[str]:
    """Install a Lens client that records calls; never sends bytes anywhere."""
    calls: list[str] = []

    class LensClient:
        def __init__(self, **_kwargs):
            pass

        def ocr(self, image_bytes, width=0, height=0, mime_type="image/jpeg"):
            calls.append("lens")
            return text

        def close(self):
            pass

    monkeypatch.setattr(engine_mod, "LensClient", LensClient)
    return calls


def stub_image_load(monkeypatch) -> None:
    """The fake image files hold no pixels; skip OpenCV decoding."""
    monkeypatch.setattr(
        OCREngine,
        "_load",
        staticmethod(
            lambda path, upscale_factor=1: np.zeros((40, 30, 3), dtype=np.uint8)
        ),
    )


# ---------------------------------------------------------------------------
# Strict guard
# ---------------------------------------------------------------------------
class TestStrictGuard:
    @pytest.mark.parametrize(
        "result,raw,expected",
        [
            ({"type": "OK", "order_id": FULL_ID}, f"Order #{FULL_ID}\n{ANCHOR}: A", True),
            ({"type": "OK", "order_id": "123456"}, f"Order #123456\n{ANCHOR}: A", False),
            ({"type": "TRUNC", "order_id": "TRUNC:123456"}, f"{ANCHOR}: A", False),
            ({"type": "FAILED", "order_id": ""}, f"{ANCHOR}: A", False),
            (
                {"type": "OK", "order_id": FULL_ID, "ambiguous": True},
                f"Order #{FULL_ID}\n{ANCHOR}: A",
                False,
            ),
            (
                {"type": "OK", "order_id": FULL_ID, "partial": True},
                f"Order #{FULL_ID}\n{ANCHOR}: A",
                False,
            ),
            ({"type": "OK", "order_id": FULL_ID}, "a plain product photo", False),
            ({"type": "OK", "order_id": "abc" + FULL_ID}, f"{ANCHOR}: A", False),
            (None, f"Order #{FULL_ID}\n{ANCHOR}: A", False),
        ],
    )
    def test_accepts_only_a_clean_full_id_on_an_order_screen(
        self, result, raw, expected
    ):
        assert win_ocr.should_accept_local_result(result, raw) is expected

    def test_full_id_min_digits_is_configurable(self):
        result = {"type": "OK", "order_id": "1234567890123456"}
        assert win_ocr.should_accept_local_result(
            result, ANCHOR, min_digits=16
        )
        assert not win_ocr.should_accept_local_result(
            result, ANCHOR, min_digits=17
        )

    def test_short_labelled_id_is_trusted_on_an_order_screen(self):
        # With the shipped ``cropped_id_is_complete`` the parser emits a short
        # labelled crop as a plain ``OK`` id carrying ``labelled=True``; the
        # guard's Tier 2 keeps it so Lens is never asked for it.
        result = {"type": "OK", "order_id": "123456", "labelled": True}
        assert win_ocr.should_accept_local_result(
            result, f"Order #123456\n{ANCHOR}: Asha"
        )

    def test_short_id_without_label_provenance_is_rejected(self):
        # A short value that did *not* come from an order label (a bare PIN,
        # phone, product or price) must still go to Lens.
        result = {"type": "OK", "order_id": "123456", "labelled": False}
        assert not win_ocr.should_accept_local_result(
            result, f"Order #123456\n{ANCHOR}: Asha"
        )
        assert not win_ocr.should_accept_local_result(
            {"type": "OK", "order_id": "123456"}, f"Order #123456\n{ANCHOR}: A"
        )

    def test_short_id_below_the_floor_is_rejected(self):
        result = {"type": "OK", "order_id": "12345", "labelled": True}
        assert not win_ocr.should_accept_local_result(
            result, f"Order #12345\n{ANCHOR}: Asha"
        )

    def test_split_digit_fragment_is_rejected(self):
        # Windows OCR dropped a space into a longer id; keeping the leading run
        # locally would freeze a truncated key and Lens would never read the
        # whole id.
        result = {"type": "OK", "order_id": "1862857093", "labelled": True}
        assert not win_ocr.should_accept_local_result(
            result, f"Order ID: 1862857093 158298\n{ANCHOR}: Asha"
        )

    def test_nineteen_digit_id_is_accepted(self):
        # The cap is 19 digits (Meesho band extended): a full 19-digit id on an
        # order-screen anchor is trusted like any other full id.
        order_id = "3582825533225874567"  # 19 digits
        result = {"type": "OK", "order_id": order_id, "labelled": True}
        assert win_ocr.should_accept_local_result(
            result, f"Order #{order_id}\n{ANCHOR}: Asha"
        )

    def test_id_longer_than_the_cap_is_rejected(self):
        # The parser never emits more than ``max_labelled_id_digits`` (19).
        order_id = "35828255332258745678"  # 20 digits
        result = {"type": "OK", "order_id": order_id, "labelled": True}
        assert not win_ocr.should_accept_local_result(
            result, f"Order #{order_id}\n{ANCHOR}: Asha"
        )

    def test_short_id_needs_an_order_screen(self):
        result = {"type": "OK", "order_id": "123456", "labelled": True}
        assert not win_ocr.should_accept_local_result(
            result, "Order #123456\nThank you"
        )


# ---------------------------------------------------------------------------
# Recognition lifecycle
# ---------------------------------------------------------------------------
class TestExtraction:
    def test_missing_runtime_degrades_to_fallback(self, monkeypatch):
        def explode():
            raise ImportError("winrt not installed")

        monkeypatch.setattr(win_ocr, "_load_winrt", explode)
        assert win_ocr.is_available() is False
        assert win_ocr.extract_text("any.jpg") is None
        assert win_ocr.status()["mode"] == "lens-fallback"

    def test_no_language_pack_degrades_to_fallback(self, monkeypatch):
        api = FakeWinRT()
        api.OcrEngine.available_recognizer_languages = []
        install_fake_winrt(monkeypatch, api)
        assert win_ocr.is_available() is False
        assert win_ocr.extract_text("any.jpg") is None
        assert "language pack" in win_ocr.status()["reason"]

    def test_text_and_elapsed_time(self, monkeypatch):
        api = FakeWinRT(text=f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        install_fake_winrt(monkeypatch, api)
        extracted = win_ocr.extract_text("any.jpg")
        assert extracted is not None
        text, elapsed = extracted
        assert FULL_ID in text
        assert elapsed >= 0
        assert win_ocr.status()["language"] == "en-US"

    def test_bitmap_and_stream_are_closed_on_success(self, monkeypatch):
        api = FakeWinRT(text="hello")
        install_fake_winrt(monkeypatch, api)
        assert win_ocr.extract_text("any.jpg") is not None
        assert len(api.streams) == 1 and len(api.bitmaps) == 1
        assert api.streams[0].closed == 1
        assert api.bitmaps[0].closed == 1
        assert api.log == ["bitmap.close", "stream.close"]

    def test_bitmap_and_stream_are_closed_on_error(self, monkeypatch):
        api = FakeWinRT(fail=True)
        install_fake_winrt(monkeypatch, api)
        assert win_ocr.extract_text("any.jpg") is None
        assert len(api.streams) == 1 and len(api.bitmaps) == 1
        assert api.streams[0].closed == 1
        assert api.bitmaps[0].closed == 1

    def test_four_threads_get_separate_engines(self, monkeypatch):
        api = FakeWinRT(text="Order #1\nDelivery Address")
        api.barrier = threading.Barrier(4)
        install_fake_winrt(monkeypatch, api)
        results: list[tuple[str, float] | None] = [None] * 4

        def run(index: int) -> None:
            results[index] = win_ocr.extract_text(f"image-{index}.jpg")

        threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
            assert not thread.is_alive(), "local OCR calls did not overlap"

        assert all(result is not None for result in results)
        assert len(api.engines) == 4, "worker threads must not share an OcrEngine"
        assert len(api.bitmaps) == 4
        assert all(bitmap.closed == 1 for bitmap in api.bitmaps)
        assert all(stream.closed == 1 for stream in api.streams)


# ---------------------------------------------------------------------------
# Engine integration
# ---------------------------------------------------------------------------
class TestEnginePipeline:
    @staticmethod
    def _fake_image(tmp_path):
        path = tmp_path / "screenshot.jpg"
        path.write_bytes(b"fake image")
        return str(path)

    def test_bare_engine_stays_lens_only(self):
        assert OCREngine().enable_win_ocr is False

    def test_build_engine_enables_local_first_by_default(self):
        assert build_engine({}).enable_win_ocr is True
        assert build_engine({"ocr": {"win_ocr": False}}).enable_win_ocr is False

    def test_build_engine_reads_the_live_skip_flag(self):
        assert build_engine({}).skip_lens_on_empty_local is True
        assert (
            build_engine({"ocr": {"skip_lens_on_empty_local": False}})
            .skip_lens_on_empty_local
            is False
        )

    def test_local_hit_skips_lens_and_is_cached(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, "Order #9999999999999999\nDelivery Address")
        backend = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=lambda path: (
                f"Order #{FULL_ID}\n{ANCHOR}: Asha",
                12.5,
            ),
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(
            cache_dir=str(tmp_path / "cache"),
            enable_win_ocr=True,
            win_ocr=backend,
        )
        result = engine.run_on_file(image)
        assert result.engine == "win_ocr"
        assert FULL_ID in result.text
        assert calls == []

        # The same text is cached with its source and a second read uses it.
        second = engine.run_on_file(image)
        assert second.engine == "win_ocr-cache"
        assert calls == []

    def test_rejected_local_text_falls_back_to_lens(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        backend = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=lambda path: (f"Order #123456\n{ANCHOR}: Asha", 9.0),
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(enable_win_ocr=True, win_ocr=backend)
        result = engine.run_on_file(image)
        assert result.engine == "lens"
        assert calls == ["lens"]

    def test_labelled_short_id_is_trusted_with_shipped_config(
        self, tmp_path, monkeypatch
    ):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        backend = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=lambda path: (f"Order #123456\n{ANCHOR}: Asha", 8.0),
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(
            cache_dir=str(tmp_path / "cache"),
            enable_win_ocr=True,
            win_ocr=backend,
            rules=Rules.from_config(
                {"extraction": {"cropped_id_is_complete": True}}
            ),
        )
        result = engine.run_on_file(image)
        assert result.engine == "win_ocr"
        assert "123456" in result.text
        assert calls == []

    def test_pin_or_phone_text_falls_back_to_lens(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        backend = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=lambda path: (
                "356002\nPIN 560001\nMobile 9876543210",
                6.0,
            ),
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(
            enable_win_ocr=True,
            win_ocr=backend,
            rules=Rules.from_config(
                {"extraction": {"cropped_id_is_complete": True}}
            ),
        )
        assert engine.run_on_file(image).engine == "lens"
        assert calls == ["lens"]

    def test_split_digit_fragment_falls_back_to_lens(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        backend = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=lambda path: (
                f"Order ID: 1862857093 158298\n{ANCHOR}: Asha",
                9.0,
            ),
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(
            enable_win_ocr=True,
            win_ocr=backend,
            rules=Rules.from_config(
                {"extraction": {"cropped_id_is_complete": True}}
            ),
        )
        assert engine.run_on_file(image).engine == "lens"
        assert calls == ["lens"]

    def test_collect_all_id_without_name_or_address_is_accepted_locally(
        self, tmp_path, monkeypatch
    ):
        # A valid local order id is trusted even when the delivery block did not
        # read: a missing name/address must not trigger a Lens upload.  The
        # caller still parses whatever details the local text carries.
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        backend = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=lambda path: (f"Order #{FULL_ID}\n{ANCHOR}", 7.0),
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(
            cache_dir=str(tmp_path / "cache"),
            enable_win_ocr=True,
            win_ocr=backend,
            rules=Rules.from_config({"extraction": {"collect": "all"}}),
        )
        result = engine.run_on_file(image)
        assert result.engine == "win_ocr"
        assert calls == []

    def test_unavailable_backend_falls_back_to_lens(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        backend = SimpleNamespace(
            is_available=lambda: False,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=lambda path: (_ for _ in ()).throw(
                AssertionError("must not OCR when unavailable")
            ),
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(enable_win_ocr=True, win_ocr=backend)
        assert engine.run_on_file(image).engine == "lens"
        assert calls == ["lens"]

    def test_backend_exception_falls_back_to_lens(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")

        def explode(path):
            raise RuntimeError("WinRT exploded")

        backend = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=explode,
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(enable_win_ocr=True, win_ocr=backend)
        assert engine.run_on_file(image).engine == "lens"
        assert calls == ["lens"]

    def test_cache_hit_bypasses_both_engines(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, "Order #0000000000000000\nDelivery Address")

        def forbidden(path):
            raise AssertionError("cache hit must not run local OCR")

        backend = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=forbidden,
        )
        image = self._fake_image(tmp_path)
        engine = OCREngine(
            cache_dir=str(tmp_path / "cache"),
            enable_win_ocr=True,
            win_ocr=backend,
        )
        digest = engine._cache.file_digest(image)
        engine._cache.put(
            digest,
            "full",
            engine._cache_settings("full", 1),
            f"Order #{FULL_ID}\n{ANCHOR}: Asha",
            source="win_ocr",
        )
        assert engine.run_on_file(image).engine == "win_ocr-cache"
        assert calls == []


# ---------------------------------------------------------------------------
# Run counters
# ---------------------------------------------------------------------------
class TestRunCounters:
    @pytest.mark.parametrize(
        "engine_name,attribute",
        [
            ("win_ocr", "win_ocr_hits"),
            ("win_ocr-cache", "ocr_cache_hits"),
            ("lens", "lens_fallbacks"),
            ("lens-cache", "ocr_cache_hits"),
        ],
    )
    def test_each_engine_decision_is_counted(
        self, tmp_path, engine_name, attribute
    ):
        orch = build_orchestrator(tmp_path, FakeAPI(), FakeOCR())
        result = FakeOCRResult(f"Order #{FULL_ID}", engine=engine_name)

        class Engine:
            def run_on_file(self, path, upscale_factor=1):
                return result

        orch.ocr = Engine()  # type: ignore[assignment]
        text, failed = orch._read_full_image("not-a-real-image.jpg")  # type: ignore[attr-defined]
        assert not failed and text
        assert getattr(orch, attribute) == 1
        assert isinstance(orch, Orchestrator)


# ---------------------------------------------------------------------------
# Config-gated Lens / focus skips
# ---------------------------------------------------------------------------
class TestSkipOptimisations:
    @staticmethod
    def _image(tmp_path):
        path = tmp_path / "screenshot.jpg"
        path.write_bytes(b"fake image")
        return str(path)

    @staticmethod
    def _empty_backend():
        """A local backend that ran cleanly and saw no text."""
        return SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=win_ocr.should_accept_local_result,
            extract_text=lambda path: ("   ", 5.0),
        )

    @staticmethod
    def _config(gate_focus_pass: bool):
        return {
            **CONFIG,
            "processing": {
                **CONFIG["processing"], "chat_workers": 1, "ocr_workers": 1,
            },
            "ocr": {**CONFIG["ocr"], "gate_focus_pass": gate_focus_pass},
        }

    @staticmethod
    def _one_image_api():
        chat = {"id": "chat-12988", "name": "12988"}
        return FakeAPI(
            chats={"12988": chat},
            messages={"chat-12988": [make_message("m1", image=True)]},
            media={"m1": b"plain product photo"},
        )

    def test_clean_empty_local_skips_lens_and_focus(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        image = self._image(tmp_path)
        engine = OCREngine(
            cache_dir=str(tmp_path / "cache"),
            enable_win_ocr=True,
            win_ocr=self._empty_backend(),
            skip_lens_on_empty_local=True,
        )

        result = engine.run_on_file(image)
        assert result.engine == "win_ocr-empty"
        assert result.text == ""
        assert result.error is None
        assert calls == []

        # The cached empty read stays a skip — not a Lens fallback.
        again = engine.run_on_file(image)
        assert again.engine == "win_ocr-empty-cache"
        assert again.text == ""
        assert calls == []

    def test_flag_off_calls_lens_on_empty_local(self, tmp_path, monkeypatch):
        stub_image_load(monkeypatch)
        calls = fake_lens(monkeypatch, f"Order #{FULL_ID}\n{ANCHOR}: Asha")
        image = self._image(tmp_path)
        engine = OCREngine(
            enable_win_ocr=True,
            win_ocr=self._empty_backend(),
            skip_lens_on_empty_local=False,
        )
        result = engine.run_on_file(image)
        assert result.engine == "lens"
        assert FULL_ID in result.text
        assert calls == ["lens"]

    def test_failed_unavailable_and_disabled_local_still_call_lens(
        self, tmp_path, monkeypatch
    ):
        stub_image_load(monkeypatch)
        image = self._image(tmp_path)
        lens_text = f"Order #{FULL_ID}\n{ANCHOR}: Asha"
        guard = win_ocr.should_accept_local_result

        # Explicitly disabled local OCR.
        calls = fake_lens(monkeypatch, lens_text)
        engine = OCREngine(
            enable_win_ocr=False,
            win_ocr=self._empty_backend(),
            skip_lens_on_empty_local=True,
        )
        assert engine.run_on_file(image).engine == "lens"
        assert calls == ["lens"]

        # Backend reports itself unavailable (must not even be called).
        calls = fake_lens(monkeypatch, lens_text)
        unavailable = SimpleNamespace(
            is_available=lambda: False,
            should_accept_local_result=guard,
            extract_text=lambda path: (_ for _ in ()).throw(
                AssertionError("must not OCR an unavailable backend")
            ),
        )
        engine = OCREngine(
            enable_win_ocr=True, win_ocr=unavailable,
            skip_lens_on_empty_local=True,
        )
        assert engine.run_on_file(image).engine == "lens"
        assert calls == ["lens"]

        # Backend returns None (no result) — not a clean read.
        calls = fake_lens(monkeypatch, lens_text)
        no_result = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=guard,
            extract_text=lambda path: None,
        )
        engine = OCREngine(
            enable_win_ocr=True, win_ocr=no_result,
            skip_lens_on_empty_local=True,
        )
        assert engine.run_on_file(image).engine == "lens"
        assert calls == ["lens"]

        # Backend raises — Lens still runs with all of its retries.
        calls = fake_lens(monkeypatch, lens_text)
        exploding = SimpleNamespace(
            is_available=lambda: True,
            should_accept_local_result=guard,
            extract_text=lambda path: (_ for _ in ()).throw(
                RuntimeError("WinRT exploded")
            ),
        )
        engine = OCREngine(
            enable_win_ocr=True, win_ocr=exploding,
            skip_lens_on_empty_local=True,
        )
        assert engine.run_on_file(image).engine == "lens"
        assert calls == ["lens"]

    @pytest.mark.parametrize(
        "text,expected",
        [
            (f"Delivery Address: Asha\n{FULL_ID}", True),
            ("garbled 123456 here", True),
            ("plain product photo", False),
            ("", False),
            ("12345", False),
        ],
    )
    def test_focus_gate_signals(self, tmp_path, text, expected):
        orch = build_orchestrator(
            tmp_path, FakeAPI(), FakeOCR(), config=self._config(True)
        )
        fields = {"order_id": "", "order_ids": []}
        assert orch._focus_gate_allows(text, fields) is expected

    def test_focus_gate_false_preserves_prior_behaviour(self, tmp_path):
        orch = build_orchestrator(
            tmp_path, FakeAPI(), FakeOCR(), config=self._config(False)
        )
        # Even a plain product photo would have got the focus pass before the
        # gate existed.  The loop still checks for an order id / focus_pass.
        assert orch._focus_gate_allows("plain product photo", {}) is True

    def test_run_logs_local_empty_skips_and_skips_focus(self, tmp_path, monkeypatch):
        orch = build_orchestrator(
            tmp_path, self._one_image_api(), FakeOCR(), config=self._config(True)
        )
        seen: list[str] = []

        def fake_focus(paths):
            seen.extend(paths)
            return [(path, "") for path in paths]

        monkeypatch.setattr(orch, "_focus_images_parallel", fake_focus)
        logs: list[str] = []
        orch.log_callback = logs.append
        orch.ocr = SimpleNamespace(  # type: ignore[assignment]
            run_on_file=lambda path, upscale_factor=1: SimpleNamespace(
                text="", error=None, engine="win_ocr-empty", confidence=0.0,
            )
        )

        orch.run(12988, 12988)

        assert orch.local_empty_skips == 1
        assert seen == [], "a clean empty local read must not get a focus pass"
        assert any("local empty skips" in line for line in logs)

    @pytest.mark.parametrize("gate,expected_calls,expected_skipped", [
        (True, 0, 1),
        (False, 1, 0),
    ])
    def test_focus_gate_is_applied_in_a_run(
        self, tmp_path, monkeypatch, gate, expected_calls, expected_skipped
    ):
        orch = build_orchestrator(
            tmp_path, self._one_image_api(), FakeOCR(), config=self._config(gate)
        )
        seen: list[str] = []

        def fake_focus(paths):
            seen.extend(paths)
            return [(path, "") for path in paths]

        monkeypatch.setattr(orch, "_focus_images_parallel", fake_focus)
        logs: list[str] = []
        orch.log_callback = logs.append

        orch.run(12988, 12988)

        assert len(seen) == expected_calls
        assert orch.focus_skipped == expected_skipped
        if expected_skipped:
            assert any("focus skipped" in line for line in logs)
