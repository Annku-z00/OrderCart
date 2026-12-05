"""
output/writer.py
================

Notepad-mode output writer.

Output format (one line per order value)::

    12988,342022570640639296     -> full order id
    12988,342022570640639297     -> a chat's *second* order (multi-order row)
    12989,TRUNC:34187320244      -> truncated order id
    12990,NAME:Priya Sharma      -> name fallback
    12991,ADDR:12 MG Road, Pune  -> address fallback
    12992,FAILED                 -> nothing extracted

With ``mode="fill"`` the writer instead updates a seller master list in place::

    12328                         -> 12328<TAB>3420026566347011
    12329                         -> 12329<TAB>341999308084544

A chat that yields no order id falls back to the customer **name**, then the
**address**, written plain so the column keeps one value.  Every master-list
line carries **exactly one** value - never several ids - and a chat with
several orders writes the name they share, or the most common name when they
differ, or the address when no name was sent (the app then flags the row for
review).  A **cropped** order id is the
order id from six digits on, so a screenshot the customer cut still fills the
line; only a chat with nothing readable at all stays blank.

**The same order sent twice is one order.**  The customers post the whole
Meesho screen and then a crop of it, so a short id whose digits are the
*prefix* of a full id in the same chat is that same order: the crop is
dropped, its name / address fill the full row's gaps, and the line gets the
**order id** rather than the customer's name (see
:func:`collapse_duplicate_crops`).  A crop matching no full id stays a row of
its own, and two genuinely different full ids still make a multi-order chat.

Notes
-----
* One chat may carry several orders, so ``write_result`` emits one row per
  distinct order id (``result["order_ids"]``); fallbacks still emit one row.
* Writes are **idempotent**: an identical ``<id>,<value>`` line that already
  exists in the file is skipped, so a safe retry (after a partial media/OCR
  failure) never duplicates rows.
* Every row is flushed to disk immediately (append + flush + fsync) so a crash
  never loses already-processed ids.
* For the atomic-append guarantee we write into ``<file>.tmp`` for full
  rewrites, but the common path is a straight ``open(..., "a")`` append, which
  is already safe (no truncation of existing data).
"""

from __future__ import annotations

import functools
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

logger = logging.getLogger(__name__)

#: A master-list line: ``12328<TAB>3420026566347011`` / ``12328`` / ``12328,342...``.
#: Only the leading internal id and everything after it are needed.
_MASTER_LINE_RE = re.compile(r"^(\s*)(\d+)(.*)$")

#: Values that are *not* a real order id and must never be pasted into the
#: seller's master list next to an internal id.
_NON_ID_VALUES = {"FAILED", "MISSING", "NONE", "N/A", "NA", "-"}


#: One lock per absolute output path, shared by *all* writer instances: a
#: manual correction builds a fresh NotepadWriter while the orchestrator
#: writes through another one.  Their read-modify-write cycles would otherwise
#: overwrite each other's rows.
_PATH_LOCKS: Dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_lock(path: str) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(path))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _locked(method):
    """Hold this file's lock for a whole read-modify-write operation."""

    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapped


def _replace_with_retry(tmp_path: str, target: str, attempts: int = 5) -> None:
    """Replace ``target`` with ``tmp_path``; retry a Windows file lock.

    On failure the original file is never opened for writing and ``.tmp`` is
    left in place for manual recovery.
    """
    delay = 0.05
    last: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            os.replace(tmp_path, target)
            return
        except PermissionError as exc:
            last = exc
            if attempt < attempts - 1:
                time.sleep(delay)
                delay *= 2
    raise last  # type: ignore[misc]


def _normalize_ids(order_ids: Union[str, Sequence[str], None]) -> List[str]:
    """Coerce a single id or a list of ids into a clean list of strings."""
    if order_ids is None:
        return []
    if isinstance(order_ids, str):
        return [order_ids] if order_ids.strip() else []
    return [str(x).strip() for x in order_ids if str(x).strip()]


def _same_id(line_id: str, key: str) -> bool:
    """True when a master-list line belongs to the run's internal id.

    Compared **numerically**, so the seller's own spelling always wins: a line
    written ``012330`` still matches chat ``12330`` and keeps its leading zero
    (the writer never rewrites the id the seller typed).  Non-numeric text
    falls back to an exact string compare.
    """
    if line_id == key:
        return True
    try:
        return int(line_id) == int(key)
    except (TypeError, ValueError):
        return False


def format_notepad_line(internal_id: Union[int, str], result: Dict[str, Any]) -> str:
    """Build the comma-separated Notepad line for one internal id.

    ``result`` is the dict returned by :func:`extractor.parser.extract_fields`
    (or an equivalent mapping produced by the orchestrator).  Supported shapes:

    * ``{"type": "OK", "order_id": "...", "order_ids": ["..."]}``
    * ``{"type": "TRUNC", "order_id": "TRUNC:..."}`` (already prefixed)
    * ``{"type": "FALLBACK_NAME", "name": "..."}``
    * ``{"type": "FALLBACK_ADDRESS", "address": "..."}``
    * ``{"type": "FAILED"}``

    A row is produced for the *first* value only — use
    :func:`format_notepad_lines` when a chat may carry several order ids.
    """
    return format_notepad_lines(internal_id, result)[0]


def _notepad_values(result: Dict[str, Any]) -> List[str]:
    """Return every output value for ``result`` (one per order id or fallback)."""
    result = result or {}
    status = str(result.get("type") or result.get("status") or "").upper()

    # ``order_rows`` carries the full row list (complete ids *and* cut-off
    # ones) when the run produced several values for one chat.
    rows = result.get("order_rows") or []
    if rows:
        values = []
        for entry in rows:
            if isinstance(entry, dict):
                value = str(entry.get("value") or "").strip()
            else:
                value = str(entry or "").strip()
            if value:
                values.append(value)
        if values:
            return values

    # --- full / truncated order id(s) ---
    # ``order_ids`` (multi-order support) wins; fall back to the single
    # ``order_id`` key, which may itself be a list or a "TRUNC:1234" string.
    ids = _normalize_ids(result.get("order_ids"))
    if not ids:
        ids = _normalize_ids(result.get("order_id"))
    if ids:
        return list(ids)

    if status == "TRUNC" and result.get("value"):
        return [f"TRUNC:{result['value']}"]
    if status in ("FALLBACK_NAME", "NAME") and result.get("name"):
        return [f"NAME:{result['name']}"]
    if status in ("FALLBACK_ADDRESS", "ADDR", "ADDRESS") and result.get("address"):
        # Collapse internal newlines so the row stays on a single line.
        return [f"ADDR:{' '.join(str(result['address']).split())}"]
    if status == "FAILED":
        return ["FAILED"]
    if result.get("name"):
        return [f"NAME:{result['name']}"]
    if result.get("address"):
        return [f"ADDR:{' '.join(str(result['address']).split())}"]
    return ["FAILED"]


def _is_printable_order_id(value: str) -> bool:
    """True when ``value`` is a real order id worth pasting into Notepad++.

    ``TRUNC:`` / ``NAME:`` / ``ADDR:`` / ``FAILED`` are *not* order numbers and
    would only clutter the seller's master list.  A six-digit crop, by
    contrast, is a valid key and is kept.
    """
    text = (value or "").strip()
    if not text:
        return False
    upper = text.upper()
    if upper.startswith("TRUNC:"):
        return False
    if upper.startswith("NAME:") or upper.startswith("ADDR:"):
        return False
    if upper in _NON_ID_VALUES:
        return False
    return True


def _single_line(value: Any) -> str:
    """Collapse newlines / tabs so a name or address stays on one master line."""
    return " ".join(str(value or "").split())


def _is_order_number(value: str) -> bool:
    """True when an **existing** line value is a bare order number.

    Used to decide what already sits next to an internal id.  A real order id
    is digits only, so a name (``Priya Sharma``), an address (``12 MG Road``)
    or a ``TRUNC:`` placeholder is recognised as weaker and may be replaced by
    a real id on a later run.
    """
    text = (value or "").strip()
    return bool(text) and text.isdigit()


def _row_digits(value: Any) -> str:
    """The bare digits of an order-id row value (``TRUNC:`` prefix stripped)."""
    text = str(value or "").strip()
    if text.upper().startswith("TRUNC:"):
        text = text[len("TRUNC:"):].strip()
    return re.sub(r"\D", "", text)


#: An order-id row is digits, optionally split by the spaces / hyphens the
#: OCR put in and optionally led by the ``#`` of a Meesho label.  Anything
#: else (a name, an address) is a fallback value, not an id, and must never
#: become the anchor of a crop collapse.
_ID_TEXT_RE = re.compile(r"^(?:TRUNC:)?#?[\d\s\-]+$", re.IGNORECASE)


def _is_id_text(value: Any) -> bool:
    """True when a row value reads like an order id (not a name / address)."""
    text = str(value or "").strip()
    return bool(text) and bool(_ID_TEXT_RE.match(text))


def _merge_details(owner: Dict[str, Any], row: Dict[str, Any]) -> None:
    """Copy the name / address ``row`` has and ``owner`` lacks onto ``owner``.

    One order, several screenshots: each detail keeps its first known value, so
    nothing the customer sent is lost when a row is dropped.
    """
    if not str(owner.get("name") or "").strip():
        owner["name"] = str(row.get("name") or "").strip()
    if not str(owner.get("address") or "").strip():
        owner["address"] = str(row.get("address") or "").strip()


#: A *full* Meesho order id has at least this many digits.  A shorter id is a
#: **crop** of one (the customers cut the back of the Meesho screen), so it can
#: be the head of a full id seen in the same chat.
_MIN_FULL_ID_DIGITS = 16


def _is_subsequence(short: str, long: str) -> bool:
    """True when every digit in ``short`` appears in ``long`` in order.

    Catches OCR errors where the same order id was read twice but one
    reading dropped a digit in the middle (e.g. ``35356015800909840``
    vs ``353560158009099840`` — the second '9' was missed).  The prefix
    check (``startswith``) only catches crops from the back; this catches
    crops from anywhere in the id.
    """
    if not short or not long or len(short) >= len(long):
        return False
    it = iter(long)
    return all(ch in it for ch in short)


def collapse_duplicate_crops(
    rows: List[Dict[str, Any]], min_full_digits: int = _MIN_FULL_ID_DIGITS
) -> List[Dict[str, Any]]:
    """Merge a cropped screenshot into the full order id it belongs to.

    The customers send the same order twice — once as the whole screen, once
    cropped.  A crop keeps the **leading** digits, so ``34886439691`` is not a
    second order: it is the head of ``348864396913126080``.

    Without this every such chat looked like a *multi-order* chat, and a
    multi-order chat deliberately never writes an order id (one id of several
    would read like a single-order chat) — so a perfectly readable chat lost
    its order id and the master list got the customer's name instead
    (chat 16799).

    A row shorter than ``min_full_digits`` is a crop candidate; it is dropped
    when its digits are the **prefix** of a full id of the same chat, and its
    name / address fill the gaps of that full row so nothing is lost.  A crop
    that matches no full id stays a row of its own — it may be another order
    whose screenshot was cut, and dropping it would lose that order.

    When **no** row reaches ``min_full_digits`` the longest row is the owner:
    the seller's chat may hold a short-but-whole id (a shorter Meesho id, or
    an id the parser accepted as complete because ``cropped_id_is_complete``
    is on) next to a crop of it.  Bailing out there left exactly the same
    two-order chat the rule exists to prevent.
    """
    if len(rows) < 2:
        return rows
    if min_full_digits <= 0:
        return rows

    fulls = [
        row for row in rows if len(_row_digits(row.get("value"))) >= min_full_digits
    ]
    if not fulls:
        # Nothing reaches the Meesho band: the longest *id-looking* row owns.
        # Only digits / spaces / hyphens count, so a name or an address row
        # (they can carry digit groups too) is never mistaken for an id.
        ids = [row for row in rows if _is_id_text(row.get("value"))]
        if len(ids) < 2:
            return rows
        longest = max(len(_row_digits(row.get("value"))) for row in ids)
        fulls = [row for row in ids if len(_row_digits(row.get("value"))) == longest]
    owners = {id(row) for row in fulls}
    full_digits = [_row_digits(row.get("value")) for row in fulls]

    #: A crop can reach the band too.  Chat 2446 sent the same order twice: the
    #: whole screen (18 digits) and its 16-digit head (the back was cut off).
    #: The shorter id is then **not** an owner of its own - it is the head of
    #: the longer id in the same chat, so the longer one owns it and the merge
    #: below drops it.
    for index, row in enumerate(fulls):
        digits = full_digits[index]
        if not digits:
            continue
        if any(
            other and len(other) > len(digits) and other.startswith(digits)
            for other_index, other in enumerate(full_digits)
            if other_index != index
        ):
            owners.discard(id(row))

    #: The first row seen for a digit string - an id posted twice is one order.
    seen: Dict[str, Dict[str, Any]] = {}
    #: digits -> the row that survives for them (a collapsed crop's owner), so a
    #: second copy of a collapsed crop still lands on the kept row.
    final: Dict[str, Dict[str, Any]] = {}

    kept: List[Dict[str, Any]] = []
    for row in rows:
        digits = _row_digits(row.get("value"))
        # Only an id-looking row can be a crop: a fallback name / address is
        # never a fragment of an order id, even when it carries digits.
        if not digits or not _is_id_text(row.get("value")):
            kept.append(row)
            continue
        twin = seen.get(digits)
        if twin is not None:
            # The very same digits twice (a re-sent screenshot): one order,
            # and the details of the second copy fill the first one's gaps.
            _merge_details(final.get(digits, twin), row)
            continue
        seen[digits] = row
        if id(row) in owners:
            kept.append(row)
            final[digits] = row
            continue
        owner = max(
            (
                full
                for full, full_d in zip(fulls, full_digits)
                if full is not row
                and full_d
                and (
                    full_d.startswith(digits)
                    or _is_subsequence(digits, full_d)
                )
            ),
            key=lambda candidate: len(_row_digits(candidate.get("value"))),
            default=None,
        )
        if owner is None:
            kept.append(row)
            final[digits] = row
            continue
        # One order, several screenshots: keep one place per detail.
        target = final.get(digits, owner)
        _merge_details(target, row)
        final[digits] = target
    return kept


def _order_rows(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The per-order rows the orchestrator attaches to a result."""
    return [
        row for row in (result.get("order_rows") or [])
        if isinstance(row, dict) and str(row.get("value") or "").strip()
    ]


#: A **cropped** order id is still the order id from this many digits on
#: (``extraction.truncated_id_min_digits`` in ``config.yaml``).  The customers
#: crop the back of the Meesho screen, so the visible ``Order #342187`` is all
#: there is of that order - but a five-digit or shorter crop is not an id.
_MIN_CROPPED_ID_DIGITS = 6


def _order_id_value(row: Dict[str, Any]) -> str:
    """The order id a row contributes, or ``""`` when the row is not an id.

    A ``TRUNC`` row is a **cropped** screenshot: from six digits on its digits
    *are* the order id and are written as they stand.  A shorter crop is not
    an id, so it is ignored here and the name / address fallback applies
    instead of pasting a fragment into the seller's list.
    """
    value = str(row.get("value") or "").strip()
    if value.upper().startswith("TRUNC:"):
        value = value[len("TRUNC:"):].strip()
    if not _is_printable_order_id(value):
        return ""
    status = str(row.get("status") or "").strip().upper()
    if status == "TRUNC" and len(re.sub(r"\D", "", value)) < _MIN_CROPPED_ID_DIGITS:
        return ""
    return value


def _most_common(values: List[str]) -> str:
    """Return the most frequent value, compared case-insensitively.

    Ties keep the first value seen, so the result is always one of the values
    the seller actually received - it is never invented.
    """
    counts: Dict[str, int] = {}
    first_seen: Dict[str, str] = {}
    for value in values:
        key = value.casefold()
        counts[key] = counts.get(key, 0) + 1
        first_seen.setdefault(key, value)
    best_key = ""
    best_count = 0
    for key, count in counts.items():
        if count > best_count:
            best_key, best_count = key, count
    return first_seen.get(best_key, "")


def _fill_choice(result: Dict[str, Any]) -> tuple[str, str, str]:
    """Decide the **single** value for one master-list line.

    A master-list line carries exactly one value - never a row of order ids -
    and it is **never left blank just because the chat was ambiguous**.  The
    seller would rather see the name they received than an empty cell.

    Returns ``(value, notice, kind)``.  ``kind`` is the short, greppable
    warning label shown in the app (``"MULTI: names differ"``) so the seller
    can tell at a glance **which** check is needed; it is empty when there is
    nothing to report.

    * ``(order_id, "", "")`` - the chat has exactly one order.  A **cropped**
      id counts as an order from six digits on (see :func:`_order_id_value`),
      so a screenshot cut at the back still fills the line.  A crop that is
      the *prefix* of a full id of the same chat is not a second order at all
      (:func:`collapse_duplicate_crops`), so the full id lands here too.
    * ``(name, "", "")`` - several orders, every one carrying the same name.
    * ``(name, notice, kind)`` - several orders where the names are **mixed**
      or some are **missing**: the most common name is used (the first one on
      a tie) and the notice asks the app to flag the row for review.  Nothing
      is invented - the name is always one the customer actually sent.  One
      name among three orders is the normal outcome of a cropped screenshot,
      so it fills the line and only the app carries the flag.
    * ``(address, notice, kind)`` / ``("", notice, kind)`` - several orders and
      **no name at all**: an order id is **never** written for a multi-order
      chat (one id would read like a single-order chat), so the address is
      used; with no address either the line stays blank and the app carries
      the warning.
    * ``(address, "", "")`` - no usable order id at all and no name; the
      address is the last thing that identifies the chat.
    * ``(name_or_address, "", "")`` - no order id at all: the normal fallback.

    Names and addresses are compared case- and whitespace-insensitively, so
    OCR noise such as ``Priya  Sharma`` still matches ``Priya Sharma``.
    """
    rows = collapse_duplicate_crops(_order_rows(result))
    if rows:
        pairs = [
            (
                _order_id_value(row),
                _single_line(row.get("name")),
                _single_line(row.get("address")),
            )
            for row in rows
        ]
        usable = [pair for pair in pairs if pair[0]]
        if not usable:
            # Not one usable id: every screenshot was too short a crop, or the
            # chat carried no order at all.  The name / address of those same
            # rows is the fallback - a five-digit fragment is never written.
            names = [name for _, name, _ in pairs if name]
            if names:
                return _most_common(names), "", ""
            addresses = [address for _, _, address in pairs if address]
            if addresses:
                return _most_common(addresses), "", ""
            return _fill_fallback_value(result), "", ""
        pairs = usable
    else:
        # Older result shapes carry ids without per-order names - trust the
        # count, but never fall back to writing several ids on one line.
        values = [
            value for value in _notepad_values(result)
            if _is_printable_order_id(value)
        ]
        pairs = [(value, "", "") for value in values]

    if not pairs:
        return _fill_fallback_value(result), "", ""

    if len(pairs) == 1:
        return pairs[0][0], "", ""

    names = [name for _, name, _ in pairs]
    present = [name for name in names if name]
    if (
        present
        and len(present) == len(names)
        and len({name.casefold() for name in present}) == 1
    ):
        # Every order, one customer: the clean case, nothing to flag.
        return present[0], "", ""

    if present:
        chosen = _most_common(present)
        missing = len(names) - len(present)
        if missing:
            kind = "MULTI: name missing"
            reason = f"{missing} without a name"
        else:
            kind = "MULTI: names differ"
            reason = "the names differ"
        return chosen, (
            f"{kind} - {len(pairs)} orders in this chat ({reason}); "
            f"the list used the name '{chosen}'"
        ), kind

    # Two or more orders: never an order id on the line - one of several ids
    # would read like a single-order chat.  The name identifies the customer;
    # the address is the last resort, then the line stays blank and the app
    # carries the warning.
    kind = "MULTI: no name"
    addresses = [address for _, _, address in pairs if address]
    if not addresses:
        chat_address = _single_line(result.get("address"))
        addresses = [chat_address] if chat_address else []
    if addresses:
        chosen_address = _most_common(addresses)
        return chosen_address, (
            f"{kind} - {len(pairs)} orders in this chat, no customer name "
            f"detected; the list used the address"
        ), kind

    return "", (
        f"{kind} - {len(pairs)} orders in this chat, no customer name and no "
        "address detected"
    ), kind


def master_list_value(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[str, str, str]:
    """Return the single master-list value for one chat's order rows.

    Public wrapper around :func:`_fill_choice` so the Orders **export** and the
    in-place notepad writer can never disagree.  ``rows`` use the Orders-table
    keys (``order_id`` / ``name`` / ``address``), one row per order.

    Returns ``(value, notice, kind)`` exactly like :func:`_fill_choice`; a
    ``FAILED`` / empty chat gives ``""``.
    """
    converted: List[Dict[str, Any]] = []
    for row in rows:
        value = str(row.get("order_id") or "").strip()
        status = "TRUNC" if value.upper().startswith("TRUNC:") else "OK"
        if status == "TRUNC":
            value = value[len("TRUNC:"):].strip()
        converted.append({
            "value": value,
            "status": status,
            "name": str(row.get("name") or "").strip(),
            "address": str(row.get("address") or "").strip(),
        })

    # The chat-level fallbacks mirror the orchestrator's result shape, so a
    # name-only / address-only row still resolves.
    return _fill_choice({
        "order_rows": converted,
        "name": next((row["name"] for row in converted if row["name"]), ""),
        "address": next(
            (row["address"] for row in converted if row["address"]), ""
        ),
    })


def _fill_fallback_value(result: Dict[str, Any]) -> str:
    """Return the plain name/address to paste when a chat has no order id.

    The fallback chain is the same one the rest of the app uses —
    **order id -> name -> address** — but written *without* the ``NAME:`` /
    ``ADDR:`` marker so the master list keeps a single plain column, exactly
    like an order-id line.

    Returns ``""`` when there is nothing to paste: a ``FAILED`` chat, or one
    whose only value is a cut-off ``TRUNC:`` id (a partial order number is
    still an order number — a name must never displace it).
    """
    for value in _notepad_values(result):
        text = str(value or "").strip()
        if not text:
            continue
        upper = text.upper()
        if upper.startswith("NAME:"):
            return _single_line(text[len("NAME:"):])
        if upper.startswith("ADDR:"):
            return _single_line(text[len("ADDR:"):])
        # A real id, a TRUNC: crop or FAILED — the fallback chain stops here.
        break
    return ""


def format_notepad_lines(
    internal_id: Union[int, str], result: Dict[str, Any]
) -> List[str]:
    """Build **every** Notepad line for one internal id.

    Multi-order chats yield one line per distinct order id, so a chat with three
    orders produces three ``<internal_id>,<order_id>`` rows.  Fallbacks
    (``TRUNC:`` / ``NAME:`` / ``ADDR:`` / ``FAILED``) still produce exactly one
    row.
    """
    return [f"{internal_id},{value}" for value in _notepad_values(result)]


class NotepadWriter:
    """Append-only writer producing the ``id,value`` Notepad format.

    Two layouts are supported:

    * ``mode="append"`` (default) — append ``<internal_id>,<order_id>`` rows at
      the end of the file.  This is the original format used by the tests and
      by ``default_file`` when it points at a ``.txt``.
    * ``mode="fill"`` — update the seller's existing master list **in place**:
      a line ``12328`` becomes ``12328<TAB>3420026566347011`` and an existing
      value is extended rather than duplicated.  A chat with no order id gets
      its name, else its address.  A row is only added for an id that has no
      line yet when the list is still new/empty (one list per day/week is the
      seller's workflow), otherwise the mismatch is logged — unless
      ``add_missing_lines`` is on, in which case a missing id gets its line
      inserted at its numeric place (see :attr:`add_missing_lines`).
    * ``mode="index"`` — the **positional** list: the line number *is* the
      internal chat id, so line ``16766`` carries chat 16766 and the file is
      blank-padded up to the highest id.  The line holds the value only
      (``348657886798916800``), never the id, because the position already
      says which chat it belongs to.
    """

    def __init__(
        self,
        path: str,
        encoding: str = "utf-8",
        mode: str = "append",
        add_missing_lines: bool = False,
    ) -> None:
        self.path = path
        self.encoding = encoding
        self._lock = _path_lock(path)
        mode_name = str(mode or "").strip().lower()
        if mode_name in ("index", "positional", "padded"):
            self.mode = "index"
        elif mode_name == "fill":
            self.mode = "fill"
        else:
            self.mode = "append"
        #: Fill mode only.  ``True`` makes a list that is **short of ids** grow:
        #: an internal id with no line yet gets one, inserted at its numeric
        #: place rather than glued to the bottom (``16774`` sits between
        #: ``16773`` and ``16775``, blank until a value arrives).  ``False``
        #: keeps the older rule - the seller's list is authoritative and a
        #: missing id is only reported (``event=notepad_line_missing``).
        self.add_missing_lines = bool(add_missing_lines)
        self._seen_cache: Optional[set] = None
        #: Set by the last :meth:`write_result` call when the chat carried
        #: several orders and the line had to be summarised.  The orchestrator
        #: turns it into a visible WARN line and a "Needs review" flag.
        self.last_notice: str = ""
        #: Short label for the same event (``"MULTI: names differ"`` /
        #: ``"MULTI: name missing"`` / ``"MULTI: no name"``), shown in the app
        #: so the seller knows which check to run.  Empty when nothing happened.
        self.last_notice_kind: str = ""
        self._ensure_parent()

    # ------------------------------------------------------------------
    def _ensure_parent(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)

    def exists(self) -> bool:
        return os.path.exists(self.path)

    def has_line(self, internal_id: Union[int, str]) -> bool:
        """True when the master list already has a line for ``internal_id``.

        The seller builds the list with the day's chat ids already in it, so a
        missing line means the list and the run range are out of sync.  The
        orchestrator uses this to say so out loud instead of silently filling
        nothing.
        """
        key = str(internal_id).strip()
        if not key:
            return False
        if self.mode == "index":
            # Positional list: line N *is* chat N, so the line always exists.
            return True
        for line in self._read_raw_lines():
            match = _MASTER_LINE_RE.match(line)
            if match and _same_id(match.group(2), key):
                return True
        return False

    @_locked
    def ensure_line(self, internal_id: Union[int, str]) -> bool:
        """Make sure the master list has a line for ``internal_id``.

        Used for a chat that yields **nothing**: the seller's list still keeps
        the internal id, so the line is there and blank instead of the id
        silently disappearing from the sequence.  In ``index`` mode that means
        padding the file to the id; in ``fill`` mode it only happens with
        :attr:`add_missing_lines` (the older rule never invents a line).
        Returns ``True`` when a line was added.
        """
        key = str(internal_id).strip()
        if not key.isdigit() or int(key) < 1:
            return False
        if self.mode == "index":
            lines = self._read_raw_lines()
            if not self._pad_lines(lines, int(key)):
                return False
            self._rewrite(lines)
            self._seen_cache = None
            return True
        if self.mode != "fill" or not self.add_missing_lines:
            return False
        if self.has_line(key):
            return False
        lines = self._read_raw_lines()
        self._insert_row(lines, key, "")
        self._rewrite(lines)
        self._seen_cache = None
        return True

    @staticmethod
    def _pad_lines(lines: List[str], position: int) -> bool:
        """Blank-pad ``lines`` until it reaches ``position``.  Returns changed."""
        padded = False
        while len(lines) < position:
            lines.append("")
            padded = True
        return padded

    def _insert_row(self, lines: List[str], key: str, value: str) -> None:
        """Insert ``<key>`` (with ``value`` when there is one) in id order.

        The seller reads the list top-to-bottom in id order, so a line that
        has to be added is dropped in at its numeric place - never glued to
        the end of the file, where it would look like a stray number.
        """
        entry = f"{key}\t{value}" if value else key
        lines.insert(self._insert_position(lines, key), entry)

    @staticmethod
    def _insert_position(lines: List[str], key: str) -> int:
        """Index where an id line for ``key`` belongs in ``lines``."""
        try:
            wanted = int(key)
        except (TypeError, ValueError):
            return len(lines)
        for index, line in enumerate(lines):
            match = _MASTER_LINE_RE.match(line)
            if not match:
                continue
            try:
                current = int(match.group(2))
            except (TypeError, ValueError):
                continue
            if current > wanted:
                return index
        return len(lines)

    # ------------------------------------------------------------------
    @_locked
    def write_result(
        self,
        internal_id: Union[int, str],
        result: Dict[str, Any],
        order_ids: Optional[Union[str, Sequence[str]]] = None,
    ) -> str:
        """Append one row **per distinct order id** for ``internal_id``.

        A multi-order chat produces several ``<internal_id>,<order_id>`` rows;
        a fallback (``TRUNC:`` / ``NAME:`` / ``ADDR:`` / ``FAILED``) produces a
        single row.  Rows identical to ones already in the file are skipped, so
        re-running a partially-failed chat never duplicates its output.  Returns
        the newline-joined lines that the result *would* produce.
        """
        if order_ids is not None:
            result = dict(result or {})
            result["order_ids"] = _normalize_ids(order_ids)
        self.last_notice = ""
        self.last_notice_kind = ""
        if self.mode == "index":
            return self._index_result(internal_id, result)
        if self.mode == "fill":
            return self._fill_result(internal_id, result)

        lines = format_notepad_lines(internal_id, result)
        for line in lines:
            if line in self._seen_lines():
                continue
            self.append_line(line)
            self._seen_lines().add(line)
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Master-list ("fill") mode
    # ------------------------------------------------------------------
    def _read_raw_lines(self) -> List[str]:
        """Every line, including the blank placeholder lines in a master list."""
        if not os.path.exists(self.path):
            return []
        with open(self.path, "r", encoding=self.encoding) as fh:
            return [line.rstrip("\n") for line in fh]

    @staticmethod
    def _split_values(rest: str) -> tuple[str, List[str]]:
        """Return ``(separator, existing_values)`` for the text after an id.

        Only the separator actually in use is split on, so an address that
        contains a comma (``12 MG Road, Pune``) stays one value on a
        tab-separated line instead of being shredded into several.
        """
        if not rest.strip():
            return "\t", []
        if rest.startswith("\t"):
            parts = rest[1:].split("\t")
            sep = "\t"
        elif rest.startswith(","):
            parts = rest[1:].split(",")
            sep = ","
        else:
            # A legacy "12328 342..." line is normalised to a tab.
            return "\t", [rest.strip()]
        values = [part.strip() for part in parts if part.strip()]
        return sep, values

    def _index_result(
        self, internal_id: Union[int, str], result: Dict[str, Any]
    ) -> str:
        """Write the value for ``internal_id`` on **line** ``internal_id``.

        The seller's list is a positional one: the line number in Notepad++
        *is* the internal chat id, so line 16766 carries chat 16766.  The file
        is blank-padded up to the id, which keeps ``line N == chat N`` for
        every id the run touches; a chat with nothing readable leaves its line
        blank instead of vanishing from the sequence::

             1                      (blank padding)
             ...
         16765                      (blank padding)
         16766   348657886798916800
         16767   348676956765407104
         16768                      (chat produced nothing)
         16774                      (gap - chat does not exist)

        A real id replaces a name/address on its line; plain text only ever
        fills a **blank** line, never overwriting a real id or a ``TRUNC:``
        crop that is already there.
        """
        key = str(internal_id).strip()
        if not key.isdigit():
            return ""
        position = int(key)
        if position < 1 or position > 2_000_000:
            logger.warning(
                "event=notepad_index_bad_id internal_id=%s", key
            )
            return ""

        decision, notice, kind = _fill_choice(result)
        self.last_notice = notice
        self.last_notice_kind = kind

        lines = self._read_raw_lines()
        padded = self._pad_lines(lines, position)
        current = lines[position - 1].strip()
        value = current
        if decision:
            if _is_order_number(decision):
                # A real id owns the line; a name or address does not.
                if not _is_order_number(current) or current == decision:
                    value = decision
            elif not _is_order_number(current) and not current.upper().startswith(
                "TRUNC:"
            ):
                value = decision

        if padded or value != lines[position - 1]:
            lines[position - 1] = value
            self._rewrite(lines)
            self._seen_cache = None
        return value

    def _fill_result(
        self, internal_id: Union[int, str], result: Dict[str, Any]
    ) -> str:
        """Place the single value for ``internal_id`` on its master-list line.

        The line always ends up with **one** value, never a row of ids::

            12328<TAB>3420026566347011     one order -> its order id
            12329<TAB>Priya Sharma         4 orders, all the same customer -> name
            12330<TAB>12 MG Road, Pune     no id, no name -> the address
            12331                          nothing readable -> blank

        When a chat carries several orders the line is still filled: the name
        they share, the most common name when they differ, else the address.
        Only a chat with no name *and* no address stays blank.  An order id is
        never written for a multi-order chat - one id of several would read
        like a single-order chat.  :attr:`last_notice` explains what happened
        and :attr:`last_notice_kind` labels it (``MULTI: ...``) so the app can
        flag the row - the notepad file itself stays clean.

        A plain value only ever fills a **blank** line: once a real id (or a
        ``TRUNC:`` crop) is there, a name never overwrites it.
        """
        key = str(internal_id).strip()
        if not key:
            return ""

        decision, notice, kind = _fill_choice(result)
        self.last_notice = notice
        self.last_notice_kind = kind
        if not decision:
            # Nothing could be written (no name, no address): the line stays
            # blank and the app carries the warning.
            return ""

        if _is_order_number(decision):
            return self._fill_id_value(key, decision)
        return self._fill_plain_value(key, decision)

    def _fill_id_value(self, key: str, value: str) -> str:
        """Paste one real order id next to ``key`` in the master list."""
        values = [value]
        lines = self._read_raw_lines()
        changed = False
        matched = False
        for index, line in enumerate(lines):
            match = _MASTER_LINE_RE.match(line)
            if not match or not _same_id(match.group(2), key):
                continue
            matched = True
            prefix = f"{match.group(1)}{match.group(2)}"
            sep, existing = self._split_values(match.group(3))
            # A previous run may have written a placeholder (TRUNC:) or a
            # name/address fallback; a real id replaces it instead of sitting
            # next to it.
            existing = [
                existing_value for existing_value in existing
                if _is_order_number(existing_value)
            ]
            new_values = [value for value in values if value not in existing]
            if not new_values:
                return "\n".join(existing)
            updated = prefix + sep + sep.join(existing + new_values)
            if updated != line:
                lines[index] = updated
                changed = True
            break

        if not matched:
            if self.add_missing_lines:
                # The list is short of this id.  Put it in at its numeric
                # place with the value it earned, so the run leaves a complete
                # list instead of one line out of sequence.
                self._insert_row(lines, key, "\t".join(values))
                changed = True
            elif not self._accepts_new_rows(key, lines):
                # The seller's master list always carries the internal id
                # already (a fresh list is made per day / week).  A missing one
                # is a real mismatch — report it instead of adding a stray
                # "12329" line at the bottom of the list.
                return ""
            else:
                lines.append(key + "\t" + "\t".join(values))
                changed = True

        if changed:
            self._rewrite(lines)
            self._seen_cache = None
        return "\n".join(values)

    def _fill_plain_value(self, key: str, value: str) -> str:
        """Write a plain (non-order-id) value onto a still-blank master line.

        Used for the name/address fallback and for the "several orders, one
        customer" rule.  A line that already carries something stronger - a
        real order id or a ``TRUNC:`` crop - keeps it: text never overwrites a
        number.
        """
        if not value:
            return ""

        lines = self._read_raw_lines()
        changed = False
        matched = False
        for index, line in enumerate(lines):
            match = _MASTER_LINE_RE.match(line)
            if not match or not _same_id(match.group(2), key):
                continue
            matched = True
            prefix = f"{match.group(1)}{match.group(2)}"
            sep, existing = self._split_values(match.group(3))
            # Anything stronger than a name - a real id or a TRUNC: crop -
            # owns the line; plain text only fills a blank one.
            if any(
                _is_order_number(existing_value)
                or existing_value.upper().startswith("TRUNC:")
                for existing_value in existing
            ):
                return ""
            if value in existing:
                return "\n".join(existing)
            updated = prefix + sep + value
            if updated != line:
                lines[index] = updated
                changed = True
            break

        if not matched:
            if self.add_missing_lines:
                self._insert_row(lines, key, value)
                changed = True
            elif not self._accepts_new_rows(key, lines):
                return ""
            else:
                lines.append(key + "\t" + value)
                changed = True

        if changed:
            self._rewrite(lines)
            self._seen_cache = None
        return value

    def _accepts_new_rows(self, key: str, lines: List[str]) -> bool:
        """True only when the master list is brand new / still empty.

        The seller keeps one master list per day (or week) and it always
        carries the internal ids already, so a chat whose id has no line is a
        real mismatch — adding ``12329<TAB>...`` at the bottom would create the
        stray "separate number" lines the seller does not want.  A missing or
        empty file, by contrast, is the first run of a new list: rows are
        added then, otherwise that list would stay empty forever.
        """
        if any(_MASTER_LINE_RE.match(line) for line in lines):
            logger.warning(
                "event=notepad_line_missing internal_id=%s path=%s",
                key,
                self.path,
            )
            return False
        return True

    def _seen_lines(self) -> set:
        """Lazily load the set of lines already on disk (for idempotent writes)."""
        if self._seen_cache is None:
            self._seen_cache = set(self.read_lines())
        return self._seen_cache

    @_locked
    def append_line(self, line: str) -> None:
        """Append a raw line, using ``.tmp`` + atomic rename for safety.

        We open in append mode and flush + ``os.fsync`` so the bytes are on
        disk before we return.  If the target file is locked we fall back to
        writing a ``.tmp`` copy and renaming over the original.
        """
        try:
            with open(self.path, "a", encoding=self.encoding, newline="\n") as fh:
                fh.write(line.rstrip("\n") + "\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:  # pragma: no cover - fsync not always supported
                    pass
            return
        except PermissionError:
            logger.warning("Output file locked, writing via .tmp: %s", self.path)

        self._atomic_append(line)

    def _atomic_append(self, line: str) -> None:
        """Fallback: copy existing content + new line into a ``.tmp`` file."""
        existing = ""
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding=self.encoding) as fh:
                    existing = fh.read()
            except OSError as exc:
                # Reading failed: an empty string here would make os.replace()
                # wipe every row the seller already collected.
                logger.error(
                    "Refusing to rewrite %s: existing content could not be read: %s",
                    self.path, exc,
                )
                raise
        tmp_path = f"{self.path}.tmp"
        with open(tmp_path, "w", encoding=self.encoding, newline="\n") as fh:
            fh.write(existing)
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write(line.rstrip("\n") + "\n")
        _replace_with_retry(tmp_path, self.path)

    @_locked
    def read_lines(self) -> List[str]:
        """Return every line currently in the file (used by tests / UI)."""
        if not os.path.exists(self.path):
            return []
        with open(self.path, "r", encoding=self.encoding) as fh:
            return [ln.rstrip("\n") for ln in fh if ln.strip()]

    # ------------------------------------------------------------------
    # Manual corrections (TRUNC / FAILED review workflow)
    # ------------------------------------------------------------------
    @_locked
    def apply_corrections(
        self,
        corrections: Mapping[int, str],
        matches: Optional[Mapping[int, str]] = None,
    ) -> int:
        """Replace the value of rows whose internal id is in ``corrections``.

        Used by the GUI review panel: after a run the seller pastes the real
        Order ID for every ``TRUNC:`` / ``FAILED`` row.  Only the value part
        after the first comma is touched — ids and unrelated lines are left
        exactly as they were.

        ``matches`` is optional: it maps an internal id to the **current**
        value of the row that should be corrected.  A chat can carry several
        orders (one row each), so without it a correction would overwrite
        every row of that chat.

        Returns the number of rows that actually changed.
        """
        normalized: Dict[int, str] = {}
        for key, value in (corrections or {}).items():
            text = str(value).strip()
            if not text:
                continue
            try:
                normalized[int(key)] = text
            except (TypeError, ValueError):
                continue
        wanted: Dict[int, str] = {}
        for key, value in (matches or {}).items():
            try:
                wanted[int(key)] = str(value).strip()
            except (TypeError, ValueError):
                continue
        if not normalized or not os.path.exists(self.path):
            return 0

        if self.mode == "fill":
            return self._apply_fill_corrections(normalized, wanted)

        if self.mode == "index":
            return self._apply_index_corrections(normalized, wanted)

        with open(self.path, "r", encoding=self.encoding) as fh:
            lines = [ln.rstrip("\n") for ln in fh]

        changed = 0
        out_lines: List[str] = []
        for line in lines:
            if not line.strip():
                continue
            head, sep, rest = line.partition(",")
            if sep:
                try:
                    key = int(head.strip())
                except ValueError:
                    key = None
                if key is not None and key in normalized:
                    if key in wanted and wanted[key] != rest.strip():
                        # Another row of the same chat - leave it alone.
                        out_lines.append(line)
                        continue
                    out_lines.append(f"{head.strip()},{normalized[key]}")
                    changed += 1
                    continue
            out_lines.append(line)

        if changed:
            self._rewrite(out_lines)
        return changed

    def _apply_fill_corrections(
        self, normalized: Dict[int, str], wanted: Dict[int, str]
    ) -> int:
        """Rewrite a corrected value inside the master-list layout."""
        lines = self._read_raw_lines()
        changed = 0
        for index, line in enumerate(lines):
            match = _MASTER_LINE_RE.match(line)
            if not match:
                continue
            try:
                key = int(match.group(2))
            except ValueError:
                continue
            if key not in normalized:
                continue
            prefix = f"{match.group(1)}{match.group(2)}"
            sep, values = self._split_values(match.group(3))
            pin = str(wanted.get(key) or "").strip()
            pin_value = (
                pin[len("TRUNC:"):].strip()
                if pin.upper().startswith("TRUNC:")
                else pin
            )
            if pin_value and pin_value not in values and pin not in values:
                # This is another order of the same chat; leave it alone.
                continue
            new_value = " ".join(str(normalized[key]).splitlines()).strip()
            if not new_value:
                continue
            if pin_value:
                values = [
                    new_value if value in (pin_value, pin) else value
                    for value in values
                ]
            else:
                values = [new_value]
            updated = prefix + (sep if values else "") + sep.join(values)
            if updated != line:
                lines[index] = updated
                changed += 1
        if changed:
            self._rewrite(lines)
        return changed

    def _apply_index_corrections(
        self, normalized: Dict[int, str], wanted: Dict[int, str]
    ) -> int:
        """Rewrite corrected values in the positional (line N == chat N) layout."""
        lines = self._read_raw_lines()  # preserves blank placeholder lines
        changed = 0
        for key, new_value in normalized.items():
            if key < 1 or key > 2_000_000:
                # A bogus id must not allocate a huge padding list.
                continue
            self._pad_lines(lines, key)
            current = lines[key - 1].strip()
            pin = str(wanted.get(key) or "").strip()
            pin_value = (
                pin[len("TRUNC:"):].strip()
                if pin.upper().startswith("TRUNC:")
                else pin
            )
            if pin_value and pin_value != current and pin != current:
                # Another value sits on this chat's line; leave it alone.
                continue
            new_text = " ".join(str(new_value).splitlines()).strip()
            if not new_text or current == new_text:
                continue
            lines[key - 1] = new_text
            changed += 1
        if changed:
            self._rewrite(lines)  # already clears _seen_cache
        return changed

    def _rewrite(self, lines: List[str]) -> None:
        """Atomically rewrite the whole file with ``lines``."""
        self._seen_cache = None  # file content changed; reload on next write
        tmp_path = f"{self.path}.tmp"
        with open(tmp_path, "w", encoding=self.encoding, newline="\n") as fh:
            for line in lines:
                fh.write(line.rstrip("\n") + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:  # pragma: no cover
                pass
        # Never fall back to open(target, "w"): a locked target means a
        # consumer has the file open, and an in-place rewrite truncates
        # their view.  Retry the rename, then leave .tmp behind.
        _replace_with_retry(tmp_path, self.path)
