"""
tests/test_media_reuse.py
=========================

Reprocess runs must not re-download the pictures that are already in
``assets/<internal_id>/<message_id><ext>``.

Why it matters: the media fetch is the slowest stage of a chat (WAHA pulls the
file from WhatsApp's CDN, 2-6 s), and a message id never points at different
bytes.  The OCR result for those bytes is already in ``assets/.ocr_cache``, so
without the reuse check a Reprocess run pays the download again for nothing.

The reuse must stay *safe*:

* only a complete image is reused (size floor + magic bytes), so a file that a
  crash half-wrote is downloaded again instead of being OCR'd as garbage;
* a new download is written to ``.part`` and then renamed, so a crash can never
  create that half-written file in the first place;
* a failed download leaves no stray ``.part`` behind.
"""

from __future__ import annotations

import os

from tests.test_phase3 import (
    CONFIG,
    FakeAPI,
    FakeOCR,
    RecordingWriter,
    build_orchestrator,
    make_message,
)

#: The full order id, not the 6-digit window the older default kept.
CONFIG_FULL_ID = {
    **CONFIG,
    "extraction": {**CONFIG["extraction"], "order_id_truncate_length": 0},
}

#: A real JPEG header plus enough filler to pass the size floor.
JPEG_BYTES = b"\xff\xd8\xff" + b"0" * 400

ORDER_TEXT = "Order ID: 342022570640639296"


def _api(media=None):
    chat = {"id": "chat-12988", "name": "12988"}
    return FakeAPI(
        chats={"12988": chat},
        messages={"chat-12988": [make_message("m1", image=True)]},
        media=media if media is not None else {"m1": JPEG_BYTES},
    )


def _build(tmp_path, api, ocr, writer):
    return build_orchestrator(tmp_path, api, ocr, writer, config=CONFIG_FULL_ID)


def _assets_dir(tmp_path):
    return tmp_path / "assets" / "12988"


class TestAssetReuse:
    def test_a_picture_already_on_disk_is_not_downloaded_again(self, tmp_path):
        assets = _assets_dir(tmp_path)
        assets.mkdir(parents=True)
        (assets / "m1.img").write_bytes(JPEG_BYTES)

        api = _api()
        writer = RecordingWriter()
        ocr = FakeOCR(texts={"m1.img": ORDER_TEXT})
        orch = _build(tmp_path, api, ocr, writer)

        summary = orch.run(12988, 12988)

        assert summary.ok == 1
        assert len(writer.rows) == 1
        assert writer.rows[0][1]["order_id"] == "342022570640639296"
        # The whole point: no WAHA round-trip for a file we already have.
        assert api.media_calls == []
        assert orch.media_reused == 1

    def test_a_truncated_file_is_downloaded_again(self, tmp_path):
        assets = _assets_dir(tmp_path)
        assets.mkdir(parents=True)
        (assets / "m1.img").write_bytes(b"\xff\xd8\xff")  # 3 bytes: a dead write

        api = _api()
        writer = RecordingWriter()
        orch = _build(tmp_path, api, FakeOCR(texts={"m1.img": ORDER_TEXT}), writer)

        summary = orch.run(12988, 12988)

        assert summary.ok == 1
        assert api.media_calls == ["m1"]
        assert (assets / "m1.img").read_bytes() == JPEG_BYTES
        assert orch.media_reused == 0

    def test_a_file_without_image_bytes_is_downloaded_again(self, tmp_path):
        """Right size, wrong content — an HTML error page saved as an image."""
        assets = _assets_dir(tmp_path)
        assets.mkdir(parents=True)
        (assets / "m1.img").write_bytes(b"<html>502 Bad Gateway</html>" * 40)

        api = _api()
        writer = RecordingWriter()
        orch = _build(tmp_path, api, FakeOCR(texts={"m1.img": ORDER_TEXT}), writer)

        orch.run(12988, 12988)

        assert api.media_calls == ["m1"]
        assert (assets / "m1.img").read_bytes() == JPEG_BYTES

    def test_a_crash_during_download_leaves_no_part_file(self, tmp_path):
        api = _api()
        api.media = {}

        def boom(msg):
            raise OSError("connection reset")

        api.download_media = boom  # type: ignore[assignment]
        orch = _build(tmp_path, api, FakeOCR(), RecordingWriter())

        summary = orch.run(12988, 12988)

        assert summary.ok == 0
        assets = _assets_dir(tmp_path)
        leftovers = list(assets.glob("*")) if assets.exists() else []
        assert leftovers == []

    def test_the_reuse_count_is_zero_for_a_fresh_run(self, tmp_path):
        api = _api()
        writer = RecordingWriter()
        orch = _build(
            tmp_path, api, FakeOCR(texts={"m1.img": ORDER_TEXT}), writer
        )

        orch.run(12988, 12988)

        assert api.media_calls == ["m1"]
        assert orch.media_reused == 0
        assert os.path.exists(os.path.join(str(tmp_path), "assets", "12988", "m1.img"))


class TestMediaFailureLogging:
    def test_a_404_is_detailed_in_the_file_and_summarised_in_the_terminal(
        self, tmp_path, caplog
    ):
        """A few expired media links must not read like a run crash."""

        def expired_link(msg):
            raise RuntimeError("download failed with status code 404")

        api = _api()
        api.download_media = expired_link  # type: ignore[assignment]
        orch = _build(tmp_path, api, FakeOCR(), RecordingWriter())
        logs: list[str] = []
        orch.log_callback = logs.append

        with caplog.at_level("INFO", logger="core.orchestrator"):
            summary = orch.run(12988, 12988)

        # State / retry behaviour is unchanged: nothing was written, so the id
        # is retried on a later run.
        assert summary.ok == 0
        assert orch.media_download_failures == 1
        # No bare per-message line in the live terminal, one aggregate instead.
        assert not any("media download failed for message" in line for line in logs)
        assert any(
            line.startswith("Media: 1 download(s) failed") for line in logs
        )
        details = [
            record.getMessage()
            for record in caplog.records
            if "event=media_download_failed" in record.getMessage()
        ]
        assert len(details) == 1
        assert "internal_id=12988" in details[0]
        assert "status code 404" in details[0]
