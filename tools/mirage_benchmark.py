"""
tools/mirage_benchmark.py
=========================

Developer-only benchmark: run **Cactus Mirage** (local, 22 MB) and **Google
Lens** (the engine `ocr/engine.py` ships) over the same folder of screenshots
and report how well the local reader holds up.

Nothing here is part of the app — `ocr/` is untouched and the orchestrator
keeps using Lens.  The point is a number to decide *whether* a local reader is
worth wiring in.

What is measured, per image
---------------------------
* every order-id-like digit run (12-18 digits) each engine produced;
* whether Mirage found the id Lens found — on the whole page, on the top 35 %
  crop and on the top 15 % crop (Mirage always fits the image into a 512 px
  frame, so the header crop is where small text survives);
* word recall / precision of Mirage's text against Lens' text;
* wall time per call, both engines.

Usage::

    py -3.12 tools/mirage_benchmark.py "C:\\Users\\rames\\Downloads\\test img"
    py -3.12 tools/mirage_benchmark.py <folder> --limit 10 --no-lens
    py -3.12 tools/mirage_benchmark.py <folder> --csv results.csv
"""

from __future__ import annotations

import argparse
import csv
import glob
import os
import re
import statistics
import sys
import time
from typing import Dict, List, Optional, Sequence, Set, Tuple
from difflib import SequenceMatcher

#: ``py tools/<script>.py`` puts ``tools/`` on ``sys.path``, not the repo root.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

#: An order-id-like run: digits with optional spaces / hyphens inside.
_RUN_RE = re.compile(r"\d[\d \-]{10,}\d")
#: Indic + other non-Latin script blocks Mirage cannot read.
_NON_LATIN_RE = re.compile(
    r"[\u0900-\u097F\u0980-\u09FF\u0A00-\u0A7F\u0A80-\u0AFF"
    r"\u0B00-\u0B7F\u0B80-\u0BFF\u0C00-\u0C7F\u0C80-\u0CFF\u0D00-\u0D7F]"
)
_WORD_RE = re.compile(r"[A-Za-z]{4,}")


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def iter_images(target: str) -> List[str]:
    """Every image under ``target`` (a file or a folder), sorted."""
    if os.path.isfile(target):
        return [target]
    found: List[str] = []
    for pattern in ("*.jpg", "*.jpeg", "*.png", "*.JPG", "*.JPEG", "*.PNG"):
        found.extend(glob.glob(os.path.join(target, "**", pattern), recursive=True))
    return sorted(set(found))


def id_runs(text: str) -> Set[str]:
    """12-18 digit runs in ``text``, spaces / hyphens removed."""
    out: Set[str] = set()
    for raw in _RUN_RE.findall(text or ""):
        digits = re.sub(r"\D", "", raw)
        if 12 <= len(digits) <= 18:
            out.add(digits)
    return out


def all_digits(lines: Sequence[str]) -> str:
    """Digits of ``lines`` concatenated in reading order (fragmentation check)."""
    return re.sub(r"\D", "", "".join(lines))


def words(text: str) -> Set[str]:
    return {w.lower() for w in _WORD_RE.findall(text or "")}


def reading_order(items: Sequence[dict]) -> List[str]:
    """Mirage text boxes, top-to-bottom then left-to-right."""
    rows = [i for i in items if (i.get("string") or "").strip()]
    rows.sort(key=lambda i: (i["bbox"][1], i["bbox"][0]))
    return [r["string"] for r in rows]


# ----------------------------------------------------------------------
# engines
# ----------------------------------------------------------------------
def lens_read(path: str, cache_dir: str) -> Tuple[str, float, Optional[str]]:
    """Google Lens text for ``path`` -> (text, ms, error)."""
    from ocr.engine import build_engine

    engine = build_engine({"ocr": {"cache": True}}, cache_dir=cache_dir)
    started = time.time()
    result = engine.run_on_file(path)
    elapsed = (time.time() - started) * 1000
    return (result.text or ""), elapsed, result.error


def mirage_read(vision, image, **kwargs) -> Tuple[List[str], float, Optional[str]]:
    started = time.time()
    try:
        result = vision.describe(
            image, sections=["text"], max_text_lines=60, text_conf=0.05, **kwargs
        )
    except Exception as exc:  # pragma: no cover - weights / transport
        return [], 0.0, str(exc)
    elapsed = (time.time() - started) * 1000
    return reading_order(result.get("text") or []), elapsed, None


def crop(image, share: float):
    width, height = image.size
    return image.crop((0, 0, width, max(1, int(height * share))))


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Mirage vs Google Lens benchmark.")
    parser.add_argument("folder", help="a folder (or single image)")
    parser.add_argument("--limit", type=int, default=0, help="max images (0 = all)")
    parser.add_argument("--no-lens", action="store_true", help="skip the Lens half")
    parser.add_argument("--csv", default="", help="write the per-image rows here")
    args = parser.parse_args(argv)

    import cactus
    from PIL import Image

    paths = iter_images(args.folder)
    if args.limit:
        paths = paths[: args.limit]
    if not paths:
        print(f"no images under {args.folder}")
        return 1

    cache_dir = os.path.join(_ROOT, "assets", ".ocr_cache_mirage_bench")
    started = time.time()
    vision = cactus.Mirage()
    print(f"Mirage ready in {time.time() - started:.2f}s")
    print(f"{len(paths)} image(s) from {args.folder}\n")

    rows: List[Dict[str, object]] = []
    for index, path in enumerate(paths, 1):
        name = os.path.basename(path)
        with Image.open(path) as opened:
            image = opened.convert("RGB")
            width, height = image.size

        lens_text, lens_ms, lens_err = ("", 0.0, "skipped")
        if not args.no_lens:
            lens_text, lens_ms, lens_err = lens_read(path, cache_dir)
        lens_ids = id_runs(lens_text)

        full_lines, full_ms, m_err = mirage_read(vision, image)
        c35_lines, c35_ms, _ = mirage_read(vision, crop(image, 0.35))
        c15_lines, c15_ms, _ = mirage_read(vision, crop(image, 0.15))

        full_ids = id_runs("\n".join(full_lines))
        c35_ids = id_runs("\n".join(c35_lines))
        c15_ids = id_runs("\n".join(c15_lines))
        mira_ids = full_ids | c35_ids | c15_ids
        mira_text = "\n".join(full_lines + c35_lines + c15_lines)

        blob35 = all_digits(c35_lines)
        blob15 = all_digits(c15_lines)
        blob_full = all_digits(full_lines)

        row = {
            "name": name,
            "size": f"{width}x{height}",
            "lens_error": lens_err or "",
            "lens_ids": " ".join(sorted(lens_ids)),
            "mirage_ids": " ".join(sorted(mira_ids)),
            "lens_ms": round(lens_ms),
            "mirage_full_ms": round(full_ms),
            "mirage_crop_ms": round(c35_ms),
            "found_full": "",
            "found_crop35": "",
            "found_crop15": "",
            "fragmented": "",
            "near_miss": "",
            "invented": "",
            "recall": "",
            "precision": "",
            "indic": "Y" if _NON_LATIN_RE.search(lens_text) else "",
        }

        if lens_ids:
            hits_full = [i for i in lens_ids if i in full_ids]
            hits_35 = [i for i in lens_ids if i in c35_ids]
            hits_15 = [i for i in lens_ids if i in c15_ids]
            row["found_full"] = f"{len(hits_full)}/{len(lens_ids)}"
            row["found_crop35"] = f"{len(hits_35)}/{len(lens_ids)}"
            row["found_crop15"] = f"{len(hits_15)}/{len(lens_ids)}"
            missed = [i for i in lens_ids if i not in mira_ids]
            if missed:
                row["fragmented"] = ",".join(
                    i for i in missed if i in blob_full or i in blob35 or i in blob15
                )
        else:
            row["found_full"] = row["found_crop35"] = row["found_crop15"] = "n/a"

        if lens_ids:
            #: A wrong-but-plausible id is the one failure this app cannot take.
            for got in sorted(mira_ids - lens_ids):
                if any(
                    SequenceMatcher(None, got, want).ratio() >= 0.9 for want in lens_ids
                ):
                    row["near_miss"] = (row["near_miss"] + "," + got).strip(",")
        else:
            row["invented"] = " ".join(sorted(mira_ids))

        lens_words = words(lens_text)
        mira_words = words(mira_text)
        if lens_words:
            row["recall"] = f"{len(lens_words & mira_words) / len(lens_words):.2f}"
        if mira_words:
            row["precision"] = f"{len(lens_words & mira_words) / len(mira_words):.2f}"

        rows.append(row)
        print(
            f"[{index:>2}/{len(paths)}] {name[:38]:38} {row['size']:>9} "
            f"lens={row['lens_ids'][:20] or '-':20} mirage={row['mirage_ids'][:20] or '-':20} "
            f"full={row['found_full']:>3} 35%={row['found_crop35']:>3} "
            f"15%={row['found_crop15']:>3} R={row['recall'] or '-':4} "
            f"P={row['precision'] or '-':4}"
        )
        if lens_err:
            print(f"           lens error: {lens_err}")
        if m_err:
            print(f"           mirage error: {m_err}")
        if row["fragmented"]:
            print(f"           id present but split across boxes: {row['fragmented']}")
        if row["near_miss"]:
            print(f"           NEAR-MISS id (plausible but wrong): {row['near_miss']}")
        if row["invented"]:
            print(f"           id found where Lens saw none: {row['invented']}")

    # ---------------------------------------------------------------- summary
    def ids_of(row: Dict[str, object]) -> Set[str]:
        return set(str(row["lens_ids"]).split())

    single = [r for r in rows if len(ids_of(r)) == 1]
    multi = [r for r in rows if len(ids_of(r)) > 1]
    none = [r for r in rows if not ids_of(r)]

    print("\n" + "=" * 78)
    print("SUMMARY")
    print("=" * 78)
    print(f"images                        : {len(rows)}")
    print(f"  one order id (Lens)         : {len(single)}")
    print(f"  several ids (multi/list)    : {len(multi)}")
    print(f"  no order id (photo / text)  : {len(none)}")
    print(f"  carrying Indic script       : {sum(1 for r in rows if r['indic'])}")

    if single:
        print(f"\nSINGLE-ORDER SCREENSHOTS ({len(single)})")
        for field, label in (
            ("found_full", "whole page"),
            ("found_crop35", "top 35 % crop"),
            ("found_crop15", "top 15 % crop"),
        ):
            hits = sum(1 for r in single if str(r[field]).startswith("1/"))
            print(f"  id exact, {label:16}: {hits}/{len(single)}")
        best = sum(
            1
            for r in single
            if any(str(r[f]).startswith("1/") for f in
                   ("found_full", "found_crop35", "found_crop15"))
        )
        print(f"  id exact, best pass  : {best}/{len(single)}")
        wrong = [r for r in single if r["near_miss"] and not
                 any(str(r[f]).startswith("1/") for f in
                     ("found_full", "found_crop35", "found_crop15"))]
        print(f"  wrong id only        : {len(wrong)}/{len(single)}")
        for r in wrong:
            print(f"    {r['name'][:40]}: mirage={r['near_miss']} lens={r['lens_ids']}")

    if multi:
        print(f"\nMULTI-ID / LIST SCREENSHOTS ({len(multi)})")
        for r in multi:
            want = len(ids_of(r))
            got = int(str(r["found_full"]).split("/")[0]) if "/" in str(r["found_full"]) else 0
            got35 = int(str(r["found_crop35"]).split("/")[0]) if "/" in str(r["found_crop35"]) else 0
            print(f"  {r['name'][:40]:40} lens {want:>2} ids, "
                  f"mirage full {got:>2}, crop {got35:>2}")

    if none:
        invented = [r for r in none if r["invented"]]
        print(f"\nNO-ID IMAGES ({len(none)}) - Mirage invented an id in "
              f"{len(invented)}")
        for r in invented:
            print(f"  {r['name'][:40]}: {r['invented']}")

    def med(key: str) -> str:
        vals = [r[key] for r in rows if isinstance(r[key], (int, float)) and r[key]]
        return f"{statistics.median(vals):.0f} ms" if vals else "-"

    print(f"\nmedian Lens              : {med('lens_ms')}")
    print(f"median Mirage whole page : {med('mirage_full_ms')}")
    print(f"median Mirage crop 35 %  : {med('mirage_crop_ms')}")

    recalls = [float(r["recall"]) for r in rows if r["recall"]]
    precisions = [float(r["precision"]) for r in rows if r["precision"]]
    if recalls:
        print(f"word recall  (median)    : {statistics.median(recalls):.2f}")
    if precisions:
        print(f"word precision (median)  : {statistics.median(precisions):.2f}")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        print(f"\ncsv -> {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
