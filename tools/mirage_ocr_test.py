"""
tools/mirage_ocr_test.py
========================

Developer-only probe: run **Cactus Mirage** (the 22 MB local vision model) over
OrderCart screenshots and print what its OCR read, optionally next to the
Google-Lens text this project already cached for the same file.

This is an *experiment*, not the app's OCR path — `ocr/engine.py` (Google Lens)
stays the engine the orchestrator uses.  The point of this script is to answer
"how good is the local reader on *our* screenshots?" before anyone wires it in.

Install (it is deliberately **not** in requirements.txt)::

    py -3.12 -m pip install -U cactus-compute

The first run downloads the engine binary and ``mirage.cact`` (~22 MB) from
Hugging Face and caches them; after that it runs fully offline.  Mirage's text
reader is **Latin script only** (95 printable ASCII + Latin-1 + Latin
Extended-A), so Hindi, Telugu and Tamil words come back as Latin garbage —
see the module's report in AGENTS.md-adjacent notes.  Digits still read fine.

Usage::

    py -3.12 tools/mirage_ocr_test.py assets/12988/ACAC0F08AEEC633F1E37E5FEFBE823F7.jpg
    py -3.12 tools/mirage_ocr_test.py assets/12988 --limit 10 --compare
    py -3.12 tools/mirage_ocr_test.py <image> --crop 0.35   # header only
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import sys
import time
from typing import List, Optional, Sequence

#: Lens cache settings this repo uses (see ``ocr.engine._cache_settings``).
_CACHE_FULL = {
    "upscale": 1,
    "jpeg_quality": 90,
    "max_pixels": 1_500_000,
    "max_dimension": 1600,
}
_CACHE_FOCUS = {
    "upscale": 1,
    "jpeg_quality": 90,
    "max_pixels": 4_000_000,
    "max_dimension": 2400,
    "focus_ratio": 0.45,
}

#: A run of digits long enough to be a Meesho order id.
_ID_RE = re.compile(r"\d{12,18}")


def _iter_images(target: str) -> List[str]:
    """Every image under ``target`` (a file or a folder), sorted."""
    if os.path.isfile(target):
        return [target]
    found: List[str] = []
    for pattern in ("*.jpg", "*.jpeg", "*.png", "*.JPG", "*.PNG"):
        found.extend(glob.glob(os.path.join(target, "**", pattern), recursive=True))
    return sorted(set(found))


def _lens_text(path: str) -> Optional[str]:
    """The cached Google-Lens text for ``path``, or ``None`` on a cache miss."""
    #: ``py tools/<script>.py`` puts ``tools/`` on ``sys.path``, not the repo
    #: root, so ``ocr.`` is not importable until the root is added.
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from ocr.cache import OCRCache
    except Exception:
        return None
    cache_dir = os.path.join(root, "assets", ".ocr_cache")
    if not os.path.isdir(cache_dir):
        return None
    cache = OCRCache(cache_dir)
    try:
        digest = cache.file_digest(path)
    except Exception:
        return None
    return cache.get(digest, "full", _CACHE_FULL) or cache.get(
        digest, "focus", _CACHE_FOCUS
    )


def _reading_order(items: Sequence[dict]) -> List[str]:
    """Mirage's text boxes, sorted top-to-bottom then left-to-right."""
    rows = [item for item in items if (item.get("string") or "").strip()]
    rows.sort(key=lambda item: (item["bbox"][1], item["bbox"][0]))
    return [row["string"] for row in rows]


def _prepare(path: str, crop: float):
    """Load ``path``, optionally keeping only its top ``crop`` share."""
    from PIL import Image

    with Image.open(path) as opened:
        image = opened.convert("RGB")
    width, height = image.size
    if crop and 0.0 < crop < 1.0:
        image = image.crop((0, 0, width, max(1, int(height * crop))))
    return image, width, height


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run Cactus Mirage OCR on screenshots.")
    parser.add_argument("target", help="an image file or a folder of images")
    parser.add_argument("--limit", type=int, default=5, help="max images (default 5)")
    parser.add_argument(
        "--crop",
        type=float,
        default=0.0,
        help="read only the top share of each image, e.g. 0.35 (default: whole page)",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="also print the cached Google-Lens text for the same file",
    )
    args = parser.parse_args(argv)

    try:
        import cactus
    except ImportError:
        print("cactus-compute is not installed:  py -3.12 -m pip install -U cactus-compute")
        return 2

    started = time.time()
    vision = cactus.Mirage()
    print(f"Mirage ready in {time.time() - started:.2f}s (crop={args.crop or 'off'})\n")

    paths = _iter_images(args.target)[: max(1, args.limit)]
    if not paths:
        print(f"no images under {args.target}")
        return 1

    hits = 0
    for path in paths:
        image, width, height = _prepare(path, args.crop)
        started = time.time()
        try:
            result = vision.describe(
                image, sections=["text"], max_text_lines=60, text_conf=0.05
            )
        except Exception as exc:  # pragma: no cover - transport / weights
            print(f"{path}: Mirage failed - {exc}")
            continue
        elapsed = (time.time() - started) * 1000
        lines = _reading_order(result.get("text") or [])

        print("=" * 78)
        print(f"{path}  ({width}x{height}, {elapsed:.0f} ms)")
        for line in lines:
            print(f"  {line}")

        blob = "".join(line.replace(" ", "") for line in lines)
        ids = _ID_RE.findall(blob)
        if ids:
            hits += 1
            print(f"  -> 12+ digit runs: {ids}")

        if args.compare:
            lens = _lens_text(path)
            if lens is None:
                print("  [lens] no cached read for this file")
            else:
                print("  [lens]")
                for line in lens.splitlines():
                    print(f"    {line}")

    print(f"\n{len(paths)} image(s), {hits} carried a 12+ digit run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
