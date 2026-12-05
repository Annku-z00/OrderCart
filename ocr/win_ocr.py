"""
ocr/win_ocr.py
==============

Local-first OCR through ``Windows.Media.Ocr`` (PyWinRT).

The hybrid pipeline runs this module before Google Lens.  It is deliberately
conservative: the text is handed to the normal OrderCart parser and only a
clean, unambiguous id next to a recognised order-screen anchor is allowed to
skip Lens.  A full-length id (16+ digits) is trusted on the anchor alone; a
*shorter* cropped id (6–15 digits) is trusted only when it carries explicit
order-label provenance and is not the front of a longer, space-split run.
Everything else falls back to the existing Lens path (cache, retries, focus
pass).

Windows OCR is optional at runtime.  A stripped build, a PC without a Windows
OCR language pack, or a machine where PyWinRT cannot initialise simply logs one
warning and uses Lens for the rest of the run.  Nothing here may break an
extraction.

Threading / memory
------------------
``processing.ocr_workers`` runs up to four screenshots at once.  Each worker
thread gets its own ``OcrEngine`` and COM apartment, so concurrent calls never
share an unguarded WinRT event loop.  Every call opens a storage stream, decodes
one ``SoftwareBitmap`` and closes both in a ``finally`` block immediately after
the recognition returns (or raises).  Nothing accumulates across a large run.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

#: Strict guard: a full Meesho id is 16+ digits (``extraction.full_id_min_digits``).
DEFAULT_FULL_ID_MIN_DIGITS = 16

#: Tier-2 floor: the shortest *labelled* id the local read may keep.  A
#: customer who crops the back of the Meesho screen leaves only the leading
#: digits (6+), and the seller's whole workflow is built on those — but only a
#: value sitting next to an explicit order label is trusted (see
#: :func:`should_accept_local_result`).
DEFAULT_SHORT_MIN_DIGITS = 6

#: Hard cap on a locally accepted id.  This mirrors the parser, which never
#: emits a labelled value longer than ``extraction.max_labelled_id_digits``
#: (**19**): a 20-digit run is rejected by ``_find_labelled_candidates``
#: before it can reach ``type="OK"``.  Raising this above the parser's limit
#: buys nothing — raise ``extraction.max_labelled_id_digits`` too if a 20-digit
#: id ever really appears.
DEFAULT_MAX_DIGITS = 19

_STATE_LOCK = threading.RLock()
_AVAILABLE: Optional[bool] = None
_LANGUAGE_TAG = ""
_UNAVAILABLE_REASON = ""
_WARNED = False
_RUNTIME_WARNED = False
_THREAD_STATE = threading.local()


# ---------------------------------------------------------------------------
# Lazy WinRT import
# ---------------------------------------------------------------------------
def _load_winrt() -> SimpleNamespace:
    """Import the exact PyWinRT projections the benchmark validated.

    Kept inside a function so importing :mod:`ocr.engine` (and therefore the
    GUI) never pays for WinRT on a build that does not use it.
    """
    from winrt.runtime import ApartmentType, init_apartment
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage import FileAccessMode, StorageFile

    return SimpleNamespace(
        ApartmentType=ApartmentType,
        init_apartment=init_apartment,
        Language=Language,
        BitmapDecoder=BitmapDecoder,
        OcrEngine=OcrEngine,
        FileAccessMode=FileAccessMode,
        StorageFile=StorageFile,
    )


def _warn_once(message: str) -> None:
    """Log the one non-fatal warning that explains the Lens fallback."""
    global _WARNED
    with _STATE_LOCK:
        if _WARNED:
            return
        _WARNED = True
    logger.warning("%s; using Google Lens for OCR", message)


def _warn_runtime_once(message: str) -> None:
    """Log one runtime failure without repeating it for every screenshot."""
    global _RUNTIME_WARNED
    with _STATE_LOCK:
        if _RUNTIME_WARNED:
            return
        _RUNTIME_WARNED = True
    logger.warning("%s; falling back to Google Lens", message)


def _pick_language(languages: Any) -> Any:
    """Prefer the benchmark's en-US recognizer, then en-GB, then any pack."""
    candidates = list(languages or [])
    by_tag = {
        str(getattr(language, "language_tag", "") or "").lower(): language
        for language in candidates
    }
    for tag in ("en-us", "en-gb"):
        if tag in by_tag:
            return by_tag[tag]
    return candidates[0] if candidates else None


def is_available() -> bool:
    """True when WinRT and at least one Windows OCR language pack are usable.

    The answer is cached for the life of the process: probing once at startup
    is enough, and a missing pack must not cost a failed COM call per image.
    """
    global _AVAILABLE, _LANGUAGE_TAG, _UNAVAILABLE_REASON
    with _STATE_LOCK:
        if _AVAILABLE is not None:
            return _AVAILABLE
        try:
            api = _load_winrt()
            language = _pick_language(api.OcrEngine.available_recognizer_languages)
            if language is None:
                raise RuntimeError("no Windows OCR language pack is installed")
            _LANGUAGE_TAG = str(getattr(language, "language_tag", "") or "")
            _AVAILABLE = True
            _UNAVAILABLE_REASON = ""
        except Exception as exc:
            _AVAILABLE = False
            _UNAVAILABLE_REASON = f"{type(exc).__name__}: {exc}"
            _warn_once(f"Windows OCR unavailable ({_UNAVAILABLE_REASON})")
        return bool(_AVAILABLE)


def status() -> Dict[str, Any]:
    """Small diagnostic dict for ``--self-test`` and support logs."""
    available = is_available()
    return {
        "available": available,
        "mode": "win_ocr" if available else "lens-fallback",
        "language": _LANGUAGE_TAG,
        "reason": _UNAVAILABLE_REASON,
    }


def reset_cache() -> None:
    """Testing helper: forget the cached availability / language answer."""
    global _AVAILABLE, _LANGUAGE_TAG, _UNAVAILABLE_REASON, _WARNED, _RUNTIME_WARNED
    with _STATE_LOCK:
        _AVAILABLE = None
        _LANGUAGE_TAG = ""
        _UNAVAILABLE_REASON = ""
        _WARNED = False
        _RUNTIME_WARNED = False
        _THREAD_STATE.engine = None
        _THREAD_STATE.apartment = False


# ---------------------------------------------------------------------------
# Thread-local WinRT state
# ---------------------------------------------------------------------------
def _ensure_apartment(api: SimpleNamespace) -> None:
    """Initialise a multi-threaded COM apartment once per worker thread."""
    if getattr(_THREAD_STATE, "apartment", False):
        return
    try:
        api.init_apartment(api.ApartmentType.MULTI_THREADED)
    except Exception as exc:  # RPC_E_CHANGED_MODE on a UI/STA thread is harmless
        logger.debug("WinRT apartment init skipped: %s", exc)
    _THREAD_STATE.apartment = True


def _engine_for_thread(api: SimpleNamespace) -> Any:
    """Return this worker thread's own ``OcrEngine`` instance."""
    engine = getattr(_THREAD_STATE, "engine", None)
    if engine is None:
        language = api.Language(_LANGUAGE_TAG) if _LANGUAGE_TAG else None
        engine = api.OcrEngine.try_create_from_language(language)
        if engine is None:
            raise RuntimeError(
                f"Windows OCR engine unavailable for language {_LANGUAGE_TAG!r}"
            )
        _THREAD_STATE.engine = engine
    return engine


# ---------------------------------------------------------------------------
# Recognition
# ---------------------------------------------------------------------------
async def _extract_async(image_path: str) -> str:
    """Read one image through a storage stream and return the recognised text."""
    api = _load_winrt()
    _ensure_apartment(api)

    stream = None
    bitmap = None
    try:
        storage_file = await api.StorageFile.get_file_from_path_async(image_path)
        stream = await storage_file.open_async(api.FileAccessMode.READ)
        decoder = await api.BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        if bitmap is None:
            raise RuntimeError("Windows OCR could not decode the image")
        result = await _engine_for_thread(api).recognize_async(bitmap)
        return "\n".join(line.text for line in result.lines)
    finally:
        # Dispose immediately: a large run must not accumulate native bitmaps
        # or open file handles across the four worker threads.
        if bitmap is not None:
            try:
                bitmap.close()
            except Exception:
                pass
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def extract_text(image_path: str) -> Optional[Tuple[str, float]]:
    """Return ``(text, elapsed_ms)``, or ``None`` when Windows OCR cannot run.

    ``None`` is the only failure signal: the caller then runs the normal Lens
    path.  An image that simply contains no text returns ``("", ms)``, which
    the parser treats as a non-order image and the strict guard rejects.
    """
    if not image_path or not is_available():
        return None
    started = time.perf_counter()
    try:
        text = asyncio.run(_extract_async(os.path.abspath(str(image_path))))
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return (text or ""), elapsed_ms
    except Exception as exc:
        logger.debug("Windows OCR failed for %s: %s", image_path, exc)
        _warn_runtime_once(f"Windows OCR failed ({type(exc).__name__}: {exc})")
        return None


# ---------------------------------------------------------------------------
# Strict guard (the benchmark-verified rule)
# ---------------------------------------------------------------------------
def _is_split_digit_fragment(raw_text: str, value: str) -> bool:
    """True when ``value`` looks like the front of a longer, space-split run.

    Windows OCR can drop a space into the middle of a 16-digit id
    (``Order ID: 1862857093 158298``).  The label-anchored pass then returns
    only the leading run (``1862857093``), which is a *fragment* of the real
    id — accepting it locally would freeze the wrong key and stop Lens from
    ever reading the whole id.  A digit run separated from ``value`` by only
    whitespace turns the Tier-2 candidate down.
    """
    if not value:
        return False
    escaped = re.escape(value)
    pattern = (
        rf"(?<!\d){escaped}\s+\d"        # value then more digits
        rf"|(?<!\d)\d+\s+{escaped}(?!\d)"  # ... or digits then value
    )
    return bool(re.search(pattern, raw_text or ""))


def should_accept_local_result(
    parsed_result: Any,
    raw_text: str,
    *,
    min_digits: int = DEFAULT_FULL_ID_MIN_DIGITS,
    short_min_digits: int = DEFAULT_SHORT_MIN_DIGITS,
    max_digits: int = DEFAULT_MAX_DIGITS,
) -> bool:
    """True only for a clean, unambiguous order id the local read can keep.

    Two tiers, both requiring an order-screen anchor and a clean ``type="OK"``
    parser result (not ambiguous, not partial, not a payment screen):

    * **Tier 1** (``len >= min_digits``, 16 by default) — the original
      benchmark-verified rule: a full-length Meesho id.
    * **Tier 2** (``short_min_digits <= len < min_digits``, 6–15 by default) —
      a *cropped* id, accepted only when it carries explicit label provenance
      (``parsed_result["labelled"]``, i.e. it sat next to ``Order ID`` /
      ``Order #`` and cleared the intervening-label / gap-depth / short-value
      guards) **and** is not the front of a longer space-split run.  A bare
      PIN, phone, AWB, price or product number never clears this — it reaches
      ``type="OK"`` only through the label pass, which rejects those.

    A value longer than ``max_digits`` (19) is refused too: the parser can
    never emit one, so it is a misread.
    """
    if not isinstance(parsed_result, dict):
        return False
    if str(parsed_result.get("type") or "").upper() != "OK":
        return False
    if parsed_result.get("ambiguous") or parsed_result.get("partial"):
        return False
    if parsed_result.get("payment_screen"):
        return False
    order_id = str(parsed_result.get("order_id") or "")
    if not order_id.isdigit() or len(order_id) > int(max_digits):
        return False

    # Imported lazily so this module stays importable without the parser's
    # heavier neighbours and so the anchor regex has exactly one definition.
    from extractor.parser import _ORDER_SCREEN_RE

    if not _ORDER_SCREEN_RE.search(raw_text or ""):
        return False

    if len(order_id) >= int(min_digits):
        return True  # Tier 1 — full-length id.

    # Tier 2 — a shorter id is trusted only with explicit label provenance and
    # no evidence it was split off a longer run.
    if len(order_id) < int(short_min_digits):
        return False
    if not parsed_result.get("labelled"):
        return False
    if _is_split_digit_fragment(raw_text, order_id):
        return False
    return True
