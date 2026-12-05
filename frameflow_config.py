"""
frameflow_config.py
===================

Small helper for loading ``config.yaml`` with sane defaults and for resolving
project-relative folders (logs/, review/, failed/, assets/).

Kept as a standalone module so both the CLI and the GUI (and the tests) can use
it without importing the heavy OCR stack.
"""

from __future__ import annotations

import copy
import os
import re
import shutil
import tempfile
from typing import Any, Callable, Dict, List

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is a hard dependency
    yaml = None  # type: ignore

# ruamel.yaml (comment-preserving round trip) is optional *and* expensive to
# import (~50 ms of parser machinery).  It is loaded on first use in
# :func:`_round_trip_yaml`, so opening the window does not pay for it; the
# frozen build ships without it (see OrderCart.spec) and falls back to PyYAML.
_ROUND_TRIP_CLASS: Any = None
_ROUND_TRIP_TRIED = False


def _round_trip_yaml() -> Any:
    """Return ruamel.yaml's ``YAML`` class, or ``None`` when it is unavailable.

    The import happens once, lazily, and only the Settings *Save* path calls
    this — loading a config at start-up never needs the round-trip parser.
    """
    global _ROUND_TRIP_CLASS, _ROUND_TRIP_TRIED
    if not _ROUND_TRIP_TRIED:
        _ROUND_TRIP_TRIED = True
        try:
            from ruamel.yaml import YAML as _YAML

            _ROUND_TRIP_CLASS = _YAML
        except Exception:  # pragma: no cover - ruamel is an optional nicety
            _ROUND_TRIP_CLASS = None
    return _ROUND_TRIP_CLASS


DEFAULT_CONFIG_PATH = "config.yaml"

# Folder names used across the app (kept in one place).
LOGS_DIR = "logs"
REVIEW_DIR = "review"
FAILED_DIR = "failed"
ASSETS_DIR = "assets"
STATE_DIR = "state"

DEFAULTS: Dict[str, Any] = {
    "whatsapp_api": {
        # neonize runs the WhatsApp multidevice protocol in-process; ``waha``
        # remains available as the HTTP fallback for an existing Docker setup.
        "provider": "neonize",
        "base_url": "http://localhost:3000",
        "api_key": "",
        "session_name": "default",
        # The WhatsApp accounts to collect from — each one is a paired neonize
        # device (or a WAHA session when that provider is selected).
        # ``[{"name": "default", "label": "Personal", "enabled": true}]``
        "accounts": [],
    },
    "timeouts": {"api_call": 30, "media_download": 60},
    # OCR is Google Lens, implemented in-tree (ocr/proto.py + ocr/lens.py):
    # a hand-written protobuf codec and one POST — no OCR dependency at all.
    # ``lens_retries`` is the number of extra attempts after the first
    # failure; ``lens_retry_backoff`` is the pause (seconds) between attempts.
    "ocr": {"upscale_factor": 1, "lens_timeout": 15,
            "lens_retries": 2, "lens_retry_backoff": 0.5,
            "jpeg_quality": 90, "max_pixels": 1500000, "max_dimension": 1600,
            "focus_pass": True, "focus_ratio": 0.45,
            # Local-first Windows.Media.Ocr fast path (strict guard, Lens
            # fallback).  Set false to force the old Lens-only behaviour.
            "win_ocr": True,
            # A *clean* empty local read is authoritative: skip Lens (and the
            # focus pass) for that picture.  Unavailable / failed local OCR is
            # never skipped — it still falls through to Lens.
            "skip_lens_on_empty_local": True,
            # Only upload the focus crop when the full-page text carries an
            # order-screen marker or a 6+ digit run (and still has no id).
            "gate_focus_pass": True,
            # Two-tier local guard bounds (see ocr/win_ocr.py).  A *labelled*
            # cropped id of at least ``win_ocr_min_digits`` digits (6) is
            # trusted locally; the hard cap ``win_ocr_max_digits`` must not
            # exceed ``extraction.max_labelled_id_digits`` (19), because the
            # parser never emits a longer labelled id.
            "win_ocr_min_digits": 6, "win_ocr_max_digits": 19,
            # Reuse an earlier read of the same pixels (see ocr/cache.py).
            "cache": True, "cache_dir": ""},
    "extraction": {
        "order_id_regex_primary": r"(?<!\d)(\d{15,19})(?:_\d+)?(?!\d)",
        "order_id_regex_generic": r"\b\d{6,20}\b",
        "pin_code_regex": r"\b\d{6}\b",
        "phone_regex": r"\b[6-9]\d{9}\b",
        "order_id_labels": [
            "Sub OrderID", "Sub Order ID", "Sub-Order No", "Sub Order No",
            "Order ID", "Order Id", "Order No", "Order Number", "OrderId",
            "Order #", "Order#", "Order I'd", "Order I’d", "Order:",
            "ऑर्डर आईडी", "ऑर्डर संख्या", "ऑर्डर नंबर", "ऑर्डर नं", "ऑर्डर #",
            "ऑर्डर:", "आर्डर आईडी", "आर्डर",
            "ஆர்டர் ஐடி", "ஆர்டர் எண்", "ஆர்டர் #", "ஆர்டர்:",
            "ఆర్డర్ ఐడి", "ఆర్డర్ ఐడీ", "ఆర్డర్ నంబర్", "ఆర్డర్ #", "ఆర్డర్:",
            "অর্ডার আইডি", "অর্ডার নম্বর", "অর্ডার নং", "অর্ডার #", "অর্ডার:",
        ],
        "name_labels": ["Customer Name", "Name", "Ship to", "Deliver to", "Receiver",
                        "Sold to", "Delivery Address", "Customer",
                        "ग्राहक", "பெயர்", "పేరు", "নাম"],
        "address_labels": ["Address", "Shipping Address", "Deliver to", "Delivery Address",
                           "पता", "முகவரி", "చిరునామా", "ঠিকানা",
                           # Full "Delivery Address" phrases first (first match wins).
                           "डिलीवरी का पता", "डिलीवरी पता", "शिपिंग पता",
                           "டெலிவரி முகவரி", "விநியோக முகவரி",
                           "డెలివరీ అడ్రసు", "డెలివరీ చిరునామా",
                           "ডেলিভারি ঠিকানা", "ডেলিভারি অ্যাড্রেস"],
        "ignore_words": ["Meesho", "Flipkart", "Amazon", "Invoice", "Order", "Address",
                         "Change", "Supplier"],
        "non_order_labels": ["SKU", "Model No", "Model", "Style",
                             "Item No", "Item Code", "Product Code", "Product ID",
                             "Qty", "Quantity", "Size", "MRP", "AWB", "Tracking",
                             "Invoice No", "GST", "HSN"],
        "eta_labels": ["ETA", "Expected", "Arriving", "Ship by", "Delivery"],
        # §3 output shape.  These defaults mirror the shipped ``config.yaml``:
        # the order id is written exactly as it appears (no short window),
        # every order of a chat becomes its own row, and a cropped id counts
        # as a complete id.  A missing/edited config.yaml must not silently
        # switch the app back to the old 6-digit workflow.
        "order_id_truncate_length": 0,
        "order_id_truncate_from": "first",
        "multi_order_output": True,
        # A cut-off order id with at least this many digits is a real order
        # key and beats the name / address fallback.
        "truncated_id_min_digits": 6,
        # A cropped order id ("Order #342581") counts as a complete id.
        "cropped_id_is_complete": True,
        # What a row collects: "single" (the order id, else the name, else
        # the address — one value per row) or "all" (the order id *and* the
        # name *and* the address in the same row).
        "collect": "single",
        # §3.2 unlabelled Meesho id band and the §3.6 list-page cap.
        "min_unlabelled_id_digits": 16,
        "max_unlabelled_id_digits": 19,
        "list_page_max_candidates": 3,
        # §3.1 label-first extraction: every order id carries a label, so the
        # unlabelled fallback is off; a 6–15 digit labelled value is a crop.
        "require_order_id_label": True,
        "full_id_min_digits": 16,
        "max_labelled_id_digits": 19,
        "partial_id_prefix": True,
        # §3.4 per-filter toggles (all on by default).
        "reject_patterns": {
            "phone": True, "pin": True, "price": True, "date": True,
            "product": True, "eta": True, "concatenation": True,
        },
        "text_message_limit": 50,
        "address_max_chars": 400,
        "truncated_min_digits": 1,
        "truncated_max_digits": 20,
    },
    "output": {
        "default_file": "orders.csv",
        "date_format": "%Y-%m-%d %H:%M:%S",
        # "append" writes id,value rows at the end.  "fill" updates an existing
        # Notepad++ master list in place (12328 -> 12328<TAB>342...).  "index"
        # is the positional list where line N *is* internal chat N (the file is
        # blank-padded and each line holds the value only).
        "notepad_mode": "append",
        # fill only: also add a line for an internal id the list does not have
        # yet (numeric order, blank when nothing was extracted).
        "notepad_add_missing_lines": False,
    },
    # Shipping labels (the Labels view).  A 4x6 inch thermal label per order,
    # with a Code128 barcode of the Order ID.  Seller details are printed in
    # the "Sold By" block; copies is the number of labels per order.
    "labels": {
        "brand": "MEESHO",
        "seller_name": "VEER HANUMAN CRAFTS",
        "seller_address": "",
        "seller_phone": "",
        "seller_gstin": "",
        "footer": "Thank you for shopping with us!",
        "show_barcode": True,
        "copies": 1,
        "width_in": 4,
        "height_in": 6,
    },
    "processing": {"delay_between_chats": 0, "max_retries": 3, "retry_backoff": 2.0,
                   "max_messages_per_chat": 50, "max_images_per_chat": 0,
                   # How many pictures of one chat are OCR'd at the same time.
                   # The Google Lens call is a network round-trip, so a small
                   # pool hides most of the latency of a multi-screenshot chat.
                   # This is also the *global* Lens budget: the orchestrator
                   # holds one BoundedSemaphore(ocr_workers) across every chat,
                   # so raising chat_workers never multiplies the uploads.
                   # 1 = the old serial behaviour.
                   "ocr_workers": 4,
                   # How many chats are scanned at the same time.  Each chat
                   # still OCRs its pictures with the pool above, and the Lens
                   # calls share that same budget, so raising this never
                   # multiplies the load on Google Lens.  The media fetch from
                   # WhatsApp's CDN is the slow part of a chat (2-6 s), so a
                   # continuous pool of 4 overlaps it with the other chats'
                   # OCR.  1 = serial.
                   "chat_workers": 4},
    # Auto-reply brain (auto_reply/).  See auto_reply/README.md before editing.
    # A plain phone-number chat gets the templates; saved names and internal-id
    # chats are silent.  OCR of incoming images uses the existing Lens engine.
    "auto_reply": {
        "enabled": False,
        "ask_order_id": (
            "👉After  order on Meesho please send details with in 30 minutes 🚨\n"
            "👉please Send 18 digit order ID number Screenshot.\n"
            "\n"
            "\n"
            "👉मीशो पर ऑर्डर देने के बाद कृपया 30 मिनट के अंदर विवरण भेजें\n"
            "\n"
            "👉कृपया 18 अंकों का ऑर्डर आईडी नंबर स्क्रीनशॉट भेजें।\n"
            "\n"
            "📌 Please do not call just message only.\n"
            "We will reply 1-3 hours ✅️\n"
            "Thanks 😊"
        ),
        "order_confirmed": "Order confirmed ✅ Thank you!",
        # Typed digits are rejected immediately with this example image and
        # caption — only a screenshot of the order screen counts.
        "example_reject_image": "",
        "reject_caption": "Please send order id number screenshot",
        # Optional MiniLM intent layer.  Leave intent_enabled off until a
        # sentence-transformers / ONNX backend is chosen.
        "intent_enabled": False,
        "intent_model": "paraphrase-multilingual-MiniLM-L12-v2",
        "intent_threshold": 0.55,
        "ack_sent": "Got it — checking your order, thanks!",
        "price_reply": (
            "The price is as shown on your Meesho order screen — "
            "please send its screenshot."
        ),
        "delivery_reply": (
            "Delivery details are on your Meesho order screen — "
            "please share its screenshot."
        ),
        "thanks_reply": "You're welcome! 😊",
        "min_delay_seconds": 4,
        "max_delay_seconds": 20,
        "long_delay_chance": 0.25,
        "long_delay_max_seconds": 30,
        "gap_after_text_seconds": 1.2,
        "max_replies_per_chat": 3,
        "cooldown_seconds": 300,
        "ask_on_text_only": True,
        # Wait for a possible order screenshot before asking for one. Any new
        # message cancels the pending ask while we check it.
        "ask_wait_seconds": 30,
        "reply_to_named_contacts": False,
        "reply_to_internal_ids": False,
        "example_image": "",
        # A confirmation needs the id screenshot and the frame photo both.
        "require_frame_photo": True,
    },
    # Online update check (updater.py).  The app compares its own commit with
    # the newest commit on this branch of the public GitHub repo and shows a
    # banner when they differ.  "Update now" only runs ``git pull --ff-only``,
    # so it is offered for a clone (source run), not for a built copy.
    "update": {
        "enabled": True,
        "repo": "Annku-z00/OrderCart",
        "branch": "main",
        "check_on_start": True,
        # The customer downloads the app once and never touches it again: a
        # newer release is downloaded, SHA-256 verified, installed and the app
        # restarts on its own.  An active OCR batch is never interrupted - the
        # install waits for it to finish.
        "auto_install": True,
        # How often a long-running app re-checks while it stays open.
        "auto_check_hours": 6,
    },
    # First-run setup wizard state.  ``first_time_setup_completed`` is the
    # backend half of the once-only flag (the UI also keeps a copy in
    # localStorage): once the seller has seen and handled the wizard — or it
    # finished on its own — it is never opened again, even when Docker
    # Desktop is closed on a later start.  Runtime problems are reported by
    # the dashboard badge, not by this wizard.
    "setup": {"first_time_setup_completed": False},
    # One-time, key-based licence activation (licence/).  The customer enters
    # an ``OC-XXXX-XXXX-XXXX`` key once; the app binds it to this PC and
    # re-checks it on every start.  ``public_key`` is the base64 Ed25519 half
    # from ``keymaker/public.key`` (empty = developer build, runs unverified);
    # ``ledger_url`` is the signed list KeyMaker publishes through git, which
    # is how a revocation reaches the customer.  ``require_online`` refuses to
    # run when that list cannot be reached (default off: an offline customer
    # keeps working, and the expiry date stays the hard stop);
    # ``offline_grace_days`` is how long a *past-due* licence may still run
    # while the online check is unavailable.
    "licence": {
        "public_key": "",
        "ledger_url": (
            "https://raw.githubusercontent.com/Annku-z00/OrderCart/main/"
            "keymaker/licenses.json"
        ),
        "require_online": False,
        "offline_grace_days": 7,
    },
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``."""
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str = DEFAULT_CONFIG_PATH, create_if_missing: bool = False) -> Dict[str, Any]:
    """Load ``config.yaml`` merged over :data:`DEFAULTS`.

    A missing or unreadable file never raises — the caller always receives a
    usable configuration dict.
    """
    data: Dict[str, Any] = {}
    if yaml is not None and os.path.isfile(path):
        try:
            # ``utf-8-sig`` transparently drops a leading UTF-8 BOM.  Notepad and
            # many Windows editors prepend one; read as plain ``utf-8`` it glues
            # to the first key ("\ufeffwhatsapp_api"), the whole block is then
            # silently dropped and the app falls back to the default base_url
            # (http://localhost:3000) -> "WAHA not reachable / 404".
            with open(path, "r", encoding="utf-8-sig") as fh:
                loaded = yaml.safe_load(fh) or {}
            if isinstance(loaded, dict):
                data = loaded
        except Exception:  # pragma: no cover - defensive
            data = {}
    elif create_if_missing and yaml is not None and not os.path.isfile(path):
        try:
            with open(path, "w", encoding="utf-8") as fh:
                yaml.safe_dump(DEFAULTS, fh, sort_keys=False, allow_unicode=True)
        except Exception:  # pragma: no cover
            pass

    # Deep-copy the defaults: a caller that edits ``config["whatsapp_api"]``
    # must never mutate the module-level DEFAULTS (which leaked between tests
    # and between two Api instances before).
    return _deep_merge(copy.deepcopy(DEFAULTS), data)


def validate_config(config: Dict[str, Any]) -> List[str]:
    """Return a list of human-readable problems in ``config``.

    A wrong regex or an out-of-range number only used to fail in the middle of
    a long run (or, worse, silently change what is extracted).  The GUI calls
    this right after loading ``config.yaml`` and logs every problem, so a typo
    is visible on the first launch instead of after 40 chats.
    """
    problems: List[str] = []
    extraction = (config or {}).get("extraction") or {}
    ocr = (config or {}).get("ocr") or {}

    for key in (
        "order_id_regex_primary",
        "order_id_regex_generic",
        "pin_code_regex",
        "phone_regex",
    ):
        value = str(extraction.get(key) or "").strip()
        if not value:
            problems.append(f"extraction.{key}: the pattern is empty")
            continue
        try:
            re.compile(value)
        except re.error as exc:
            problems.append(f"extraction.{key}: invalid regex ({exc})")

    collect = str(extraction.get("collect") or "single").strip().lower()
    if collect not in ("single", "all"):
        problems.append(
            f"extraction.collect: {collect!r} is not 'single' or 'all'"
        )

    truncate = extraction.get("order_id_truncate_length", 0)
    try:
        if int(truncate) < 0:
            problems.append("extraction.order_id_truncate_length: must be >= 0")
    except (TypeError, ValueError):
        problems.append("extraction.order_id_truncate_length: not a number")

    for key, minimum in (("lens_timeout", 1), ("lens_retries", 0),
                         ("upscale_factor", 1)):
        try:
            if float(ocr.get(key, minimum)) < minimum:
                problems.append(f"ocr.{key}: must be >= {minimum}")
        except (TypeError, ValueError):
            problems.append(f"ocr.{key}: not a number")

    # Two-tier local-OCR guard bounds (see ocr/win_ocr.py).  The short floor
    # must be sane and the cap may never sit below it; a cap above the parser's
    # ``extraction.max_labelled_id_digits`` is allowed but buys nothing.
    try:
        win_min = int(ocr.get("win_ocr_min_digits", 6))
        win_max = int(ocr.get("win_ocr_max_digits", 19))
        if win_min < 1:
            problems.append("ocr.win_ocr_min_digits: must be >= 1")
        if win_max < win_min:
            problems.append(
                "ocr.win_ocr_max_digits: must be >= ocr.win_ocr_min_digits"
            )
    except (TypeError, ValueError):
        problems.append(
            "ocr.win_ocr_min_digits / ocr.win_ocr_max_digits: not a number"
        )

    processing = (config or {}).get("processing") or {}
    try:
        if int(processing.get("ocr_workers", 1)) < 1:
            problems.append("processing.ocr_workers: must be >= 1")
    except (TypeError, ValueError):
        problems.append("processing.ocr_workers: not a number")

    try:
        if int(processing.get("chat_workers", 1)) < 1:
            problems.append("processing.chat_workers: must be >= 1")
    except (TypeError, ValueError):
        problems.append("processing.chat_workers: not a number")

    return problems


def load_round_trip(path: str) -> Any:
    """Load ``config.yaml`` for a comment-preserving rewrite (or ``None``)."""
    round_trip = _round_trip_yaml()
    if round_trip is None or not os.path.isfile(path):
        return None
    try:
        parser = round_trip()
        parser.preserve_quotes = True
        # ``utf-8-sig`` drops a leading BOM so the round-trip loader sees the
        # same keys as :func:`load_config` (a BOM would otherwise become part of
        # the first key and break the comment-preserving rewrite).
        with open(path, "r", encoding="utf-8-sig") as fh:
            return parser.load(fh)
    except Exception:  # pragma: no cover - defensive
        return None


def config_file_error(path: str) -> str:
    """Return why ``config.yaml`` cannot be trusted, or ``""`` when it is valid.

    A missing file is valid (there is nothing to preserve).  An existing file
    that PyYAML cannot parse is *not* valid: saving over it would silently
    replace the seller's settings with defaults.
    """
    if not os.path.isfile(path):
        return ""
    if yaml is None:
        return "PyYAML is not installed, so config.yaml cannot be validated"
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            loaded = yaml.safe_load(fh)
    except Exception as exc:
        return f"invalid YAML ({exc})"
    if loaded is not None and not isinstance(loaded, dict):
        return "the top-level YAML value is not a mapping"
    return ""


def _atomic_write_text(path: str, write: Callable[[Any], None]) -> bool:
    """Write through a temp file in the target directory, fsync, then replace."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            prefix=".config-", suffix=".tmp", dir=directory
        )
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            write(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, path)
        return True
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        return False


def _backup_config(path: str) -> bool:
    """Atomically rotate the current config to ``config.yaml.bak``."""
    backup_path = path + ".bak"
    directory = os.path.dirname(os.path.abspath(path)) or "."
    try:
        fd, temp_path = tempfile.mkstemp(
            prefix=".config-bak-", suffix=".tmp", dir=directory
        )
    except OSError:
        return False
    try:
        with os.fdopen(fd, "wb") as dst, open(path, "rb") as src:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(temp_path, backup_path)
        return True
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        return False


def atomic_write_config(path: str, write: Callable[[Any], None]) -> bool:
    """Validate, back up, then atomically replace ``config.yaml``.

    Returns ``False`` without touching the existing file when it is corrupt or
    when the backup cannot be written.  Callers must surface that failure
    instead of reporting a successful save.
    """
    if config_file_error(path):
        return False
    if os.path.isfile(path) and not _backup_config(path):
        return False
    return _atomic_write_text(path, write)


def dump_round_trip(path: str, data: Any) -> bool:
    """Write a round-trip config back, comments included.  False on failure."""
    round_trip = _round_trip_yaml()
    if round_trip is None:
        return False
    try:
        parser = round_trip()
        parser.preserve_quotes = True
        return atomic_write_config(path, lambda fh: parser.dump(data, fh))
    except Exception:  # pragma: no cover - defensive
        return False


def ensure_dirs(root: str = ".") -> Dict[str, str]:
    """Create and return the standard working folders."""
    folders = {
        "logs": os.path.join(root, LOGS_DIR),
        "review": os.path.join(root, REVIEW_DIR),
        "failed": os.path.join(root, FAILED_DIR),
        "assets": os.path.join(root, ASSETS_DIR),
        "state": os.path.join(root, STATE_DIR),
    }
    for folder in folders.values():
        os.makedirs(folder, exist_ok=True)
    return folders
