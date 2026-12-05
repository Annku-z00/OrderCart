"""``sign_cli.py`` - the bridge between KeyMaker.exe (C) and the msguard signer.

The native C GUI (``KeyMaker.c``) owns everything a Windows app does well:
Win32 controls, DPAPI config, WinHTTP, the clipboard.  It deliberately does
**not** re-implement RSA-2048, because a second signer written in C would have
to reproduce ``msguard``'s byte-exact PKCS#1 v1.5 + canonical-JSON scheme
(``json.dumps(sort_keys=True, separators=(',',':'))``) character for character;
one stray space would make every key the tool mints unverifiable in OrderCart.

So the C side writes the request as JSON on stdin and reads the signed ledger
document back on stdout.  This module is the only place that touches the
private key.

Usage (called by KeyMaker.exe)::

    python sign_cli.py generate <request.json>      -> signed document on stdout
    python sign_cli.py revoke   <request.json>      -> signed document on stdout
    python sign_cli.py version                      -> prints the schema version

The request shapes are documented in :func:`_cmd_generate`.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

# Import from the project root, whether this runs from source or beside the exe.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from msguard import keyfmt, ledger, rsa  # noqa: E402
from msguard.hwid import (
    PC_ID_DISPLAY_DIGITS,
    PC_ID_LEGACY_DISPLAY_DIGITS,
    normalize_pc_id,
)

#: Where the private key lives, in the order the seller's machine has them.
_KEY_CANDIDATES = (
    os.path.join(_HERE, "private.pem"),
    os.path.join(_ROOT, "msguard_keys", "private.pem"),
)


def _die(message: str, code: int = 2) -> "None":
    """Report a problem on stderr and exit non-zero (the C side shows it)."""
    sys.stderr.write(str(message).rstrip() + "\n")
    raise SystemExit(code)


def _load_private_key() -> "rsa.PrivateKey":
    for path in _KEY_CANDIDATES:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    return rsa.load_private_key(handle.read())
            except Exception as exc:
                _die(f"the signing key at {path} is unreadable: {exc}")
    _die(
        "no signing key found - expected private.pem next to KeyMaker.exe "
        "or in msguard_keys/ in the project folder"
    )
    raise AssertionError("unreachable")


def _is_ledger_shape(text: str) -> bool:
    """True when ``text`` carries a ``rows`` array (a real ledger document)."""
    try:
        raw = json.loads(str(text or "").lstrip("\ufeff"))
    except Exception:
        return False
    return isinstance(raw, dict) and isinstance(raw.get("rows"), list)


def _load_existing(path: str, private_key: "rsa.PrivateKey") -> List[Dict[str, Any]]:
    """Read the current ledger rows, or start empty when there is no ledger yet.

    A ledger that exists but does **not** verify is refused instead of being
    overwritten: silently replacing it would drop every other customer's key.

    A file that is *not* a ledger at all (the Gist's seed document - just
    ``{"updated_at": …, "licenses": []}`` - or any other JSON left beside the
    exe) carries no rows to keep, so it starts empty instead of blocking the
    very first publish.
    """
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        _die(f"the existing licence list could not be read ({exc}); fix or remove it")
    if not _is_ledger_shape(text):
        return []
    try:
        document = ledger.loads(text)
    except Exception as exc:
        _die(f"the existing licence list could not be read ({exc}); fix or remove it")
    ok, why = ledger.verify_document(private_key.public, document)
    if not ok:
        _die(
            f"the existing licence list does not verify ({why}); refusing to "
            "overwrite it - fix or remove the file first"
        )
    rows = document.get("rows")
    return list(rows) if isinstance(rows, list) else []


def _clean_pc_id(value: Any) -> str:
    """Accept ``OC-XXXX-XXXX-XXXX`` or a full hash; store the canonical form."""
    text = str(value or "").strip()
    if not text:
        _die("the PC ID is empty - paste the one from the activation screen")
    digits = normalize_pc_id(text)
    allowed = (PC_ID_DISPLAY_DIGITS, 64) + PC_ID_LEGACY_DISPLAY_DIGITS
    if len(digits) not in allowed:
        _die(
            f"the PC ID must be OC-XXXX-XXXX-XXXX or a 64-character hash "
            f"(got {len(digits)} characters)"
        )
    return digits


def _resolve_expiry(request: Dict[str, Any]) -> str:
    """``lifetime`` or ``YYYY-MM-DD``; a preset wins when it is sent."""
    preset = str(request.get("preset") or "").strip().lower()
    today = date.today()
    if preset in ("lifetime", "forever", "never"):
        return ledger.LIFETIME
    days = {"1month": 31, "3months": 93, "1year": 366}.get(preset)
    if days:
        return (today + timedelta(days=days)).isoformat()
    raw = str(request.get("expiry") or "").strip()
    if not raw:
        return today.isoformat()
    return ledger.normalize_expiry(raw)


#: Plain keys live **only** here (beside the exe, never published): the public
#: ledger carries a hash, and re-signing a row needs the key itself to rebuild
#: the canonical message.  The Python KeyMaker keeps the same record in
#: ``clients.json``.
_KEYS_FILE = "keys.local.json"


def _keys_path(request: Dict[str, Any]) -> str:
    base = str(request.get("path") or "")
    if not base:
        return ""
    return os.path.join(os.path.dirname(os.path.abspath(base)), _KEYS_FILE)


def _load_key_map(request: Dict[str, Any]) -> Dict[str, str]:
    """The plain-key map beside the ledger.

    A file that exists but cannot be parsed is a HARD failure: the old code
    returned ``{}`` and the next generate/revoke rewrote the map from that
    empty dict, silently destroying every stored plain key - after which no
    published row could ever be revoked or rebound again.  A missing file is
    still fine (first run); a corrupt one must stop the tool.
    """
    path = _keys_path(request)
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception as exc:
        _die(
            f"{_KEYS_FILE} exists but could not be read ({exc}) - refusing to "
            "continue: saving now would destroy the stored plain keys and "
            "every published licence would become impossible to revoke. "
            "Restore the file from a backup and retry."
        )
    if not isinstance(data, dict):
        _die(f"{_KEYS_FILE} is not a key map - refusing to continue")
    return {str(k): str(v) for k, v in data.items()}


def _save_key_map(request: Dict[str, Any], mapping: Dict[str, str]) -> None:
    path = _keys_path(request)
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8", newline="") as handle:
            json.dump(mapping, handle, indent=2, sort_keys=True)
    except OSError as exc:
        # A write failure here loses the plain-key lookup, not the published
        # ledger - but it must be LOUD: the seller needs to know the next
        # revoke/rebind will not find these keys.
        _die(f"{_KEYS_FILE} could not be saved ({exc}) - the plain keys are "
             "not stored; revoke/rebind of existing rows will fail")


def _write_local(path: str, document_text: str) -> None:
    """Keep the local mirror in step with what gets published.

    ``licenses.json`` beside the exe is the source the *next* generate appends
    to, so it has to be written as well as returned - otherwise every run
    would start from an empty list and drop the previous customers.
    """
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(document_text)
    except OSError as exc:
        _die(f"the licence list could not be saved to {path}: {exc}")


def _cmd_generate(request: Dict[str, Any]) -> Dict[str, Any]:
    """Mint one key and return the re-signed document.

    Request::

        {"customer": "…", "pc_id": "OC-…", "preset": "1month",
         "expiry": "YYYY-MM-DD", "path": "/local/licenses.json",
         "existing_key": "MSH-…"}

    ``existing_key`` (optional) re-signs that key instead of minting a new one -
    the same path the "change expiry" case uses.  ``rebind`` (optional, truthy)
    matches the record by customer name instead; it needs that row's plain key
    in ``keys.local.json`` and refuses (writing nothing) when it is missing.
    """
    customer = str(request.get("customer") or "").strip()
    if not customer:
        _die("the customer name is empty")
    pc_id = _clean_pc_id(request.get("pc_id"))
    expiry = _resolve_expiry(request)
    private_key = _load_private_key()

    key_map = _load_key_map(request)
    prior = _load_existing(str(request.get("path") or ""), private_key)

    # A brand-new key, unless this is a re-issue / rebind of a record that is
    # already published.  A rebind matches the customer name, which is only
    # safe while the plain key is still in keys.local.json - see below.
    existing = str(request.get("existing_key") or "").strip()
    rebind = str(request.get("rebind") or "").strip().lower() in ("1", "true", "yes")
    if not existing and rebind and customer:
        # Matching by customer is only safe when the row's **plain** key is
        # still in keys.local.json: re-signing needs the key itself, and the
        # published row carries only its hash.  Without it the rebind would
        # have to invent a new identity for a row that is still published, so
        # refuse before anything is written and let the seller delete it.
        #
        # Scan **every** matching row before deciding: a plain-key row early in
        # the list must not stop the scan and hide a keyless row later on, or
        # the publish loop would carry that keyless row over **active** - a
        # duplicate live licence for the same customer.
        plain_found = ""
        keyless: List[Dict[str, Any]] = []
        for item in prior:
            if str(item.get("customer") or "").strip().lower() != customer.lower():
                continue
            plain = key_map.get(str(item.get("key_hash") or ""), "")
            if plain:
                if not plain_found:
                    plain_found = plain
                continue
            keyless.append(item)
        # An already-revoked keyless row carries no live licence, so it is safe
        # to leave in place; only a keyless row that is still active blocks.
        blocking = [
            item for item in keyless
            if str(item.get("status") or "").lower() != "revoked"
        ]
        if blocking:
            named = "; ".join(
                "{0} ({1})".format(
                    str(item.get("key_hash") or "(no hash)"),
                    str(item.get("key_hint") or "no hint"),
                )
                for item in blocking
            )
            _die(
                f"cannot rebind '{customer}': the published row {named} has no "
                f"plain key in {_KEYS_FILE}, so it cannot be re-signed. Delete "
                "that row and generate a new key."
            )
        existing = plain_found
    license_key = keyfmt.format_key(existing) if existing else keyfmt.new_key()

    row = ledger.LedgerRow(
        license_key=license_key,
        pc_id=pc_id,
        customer=customer,
        expiry=expiry,
        status=ledger.STATUS_ACTIVE,
        issued_at=datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    published = []
    # Existing rows keep their **own** key: re-signing one with this new key
    # would repoint it at the wrong customer's licence.
    for item in prior:
        if str(item.get("key_hash") or "") == keyfmt.key_hash(license_key):
            continue                        # re-issuing this very key below
        plain = key_map.get(str(item.get("key_hash") or ""), "")
        if not plain:
            published.append(item)          # no plain key: keep the signed row
            continue
        rebuilt = ledger.LedgerRow.from_dict(item, plain)
        rebuilt.sign(private_key)
        published.append(rebuilt.to_dict())
    row.sign(private_key)
    published.append(row.to_dict())
    stamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = ledger.document_payload(published, stamp, private_key.public.key_id)
    document = dict(payload)
    document["signature"] = rsa.sign_b64(private_key, ledger.canonical_json(payload))

    text = ledger.dumps(document)
    _write_local(str(request.get("path") or ""), text)
    key_map[keyfmt.key_hash(license_key)] = license_key
    _save_key_map(request, key_map)
    return {
        "ok": True,
        "key": license_key,
        "key_hint": keyfmt.key_hint(license_key),
        "expiry": expiry,
        "pc_id": pc_id,
        "document": text,
        "rows": len(published),
    }


def _cmd_delete(request: Dict[str, Any]) -> Dict[str, Any]:
    """Remove matching rows from the local staging list entirely.

    Revoke keeps the record (the customer sees "revoked"); delete forgets the
    licence ever existed.  Both are local until Git Push publishes them.
    """
    needle = str(request.get("match") or "").strip()
    if not needle:
        _die("nothing to delete - paste a key or type the customer name")
    private_key = _load_private_key()
    existing = _load_existing(str(request.get("path") or ""), private_key)
    if not existing:
        _die("the licence list is empty - nothing to delete")

    low = needle.lower()
    try:
        wanted_hash = keyfmt.key_hash(needle)
    except Exception:
        wanted_hash = ""

    key_map = _load_key_map(request)
    kept, removed, published = 0, 0, []
    for item in existing:
        matched = (
            str(item.get("key_hash") or "") == wanted_hash
            or low in str(item.get("customer") or "").lower()
            or low in str(item.get("key_hint") or "").lower()
        )
        if matched:
            removed += 1
            key_map.pop(str(item.get("key_hash") or ""), None)
            continue
        kept += 1
        plain = key_map.get(str(item.get("key_hash") or ""), "")
        if plain:
            rebuilt = ledger.LedgerRow.from_dict(item, plain)
            rebuilt.sign(private_key)
            published.append(rebuilt.to_dict())
        else:
            published.append(item)      # no plain key: keep the signed row

    if not removed:
        _die(f"no licence matched '{needle}'")

    _save_key_map(request, key_map)
    if kept:
        stamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = ledger.document_payload(published, stamp, private_key.public.key_id)
        document = dict(payload)
        document["signature"] = rsa.sign_b64(private_key, ledger.canonical_json(payload))
        text = ledger.dumps(document)
    else:
        # Every row went: publish an empty, still-valid document.
        stamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = ledger.document_payload([], stamp, private_key.public.key_id)
        document = dict(payload)
        document["signature"] = rsa.sign_b64(private_key, ledger.canonical_json(payload))
        text = ledger.dumps(document)

    _write_local(str(request.get("path") or ""), text)
    return {"ok": True, "removed": removed, "kept": kept,
            "document": text, "rows": len(published)}


def _cmd_revoke(request: Dict[str, Any]) -> Dict[str, Any]:
    """Mark matching rows revoked (by key, key hint or customer name)."""
    needle = str(request.get("match") or "").strip()
    if not needle:
        _die("nothing to revoke - paste a key or type the customer name")
    private_key = _load_private_key()
    existing = _load_existing(str(request.get("path") or ""), private_key)
    if not existing:
        _die("the licence list is empty - nothing to revoke")

    low = needle.lower()
    wanted_hash = ""
    try:
        wanted_hash = keyfmt.key_hash(needle)
    except Exception:
        wanted_hash = ""

    key_map = _load_key_map(request)

    def _matches(item: Dict[str, Any]) -> bool:
        return (
            str(item.get("key_hash") or "") == wanted_hash
            or low in str(item.get("customer") or "").lower()
            or low in str(item.get("key_hint") or "").lower()
        )

    # Decide first, write later: a row whose plain key is gone cannot be
    # re-signed as "revoked", and carrying it over active would answer "ok"
    # while the customer keeps working.  The whole command must write nothing
    # when that happens, so the seller can restore keys.local.json or Delete.
    matched = [item for item in existing if _matches(item)]
    if not matched:
        _die(f"no licence matched '{needle}'")
    keyless = [
        (
            str(item.get("customer") or "").strip() or "(no name)",
            str(item.get("key_hash") or "(no hash)"),
        )
        for item in matched
        if not key_map.get(str(item.get("key_hash") or ""), "")
    ]
    if keyless:
        named = "; ".join(f"{name} ({row_hash})" for name, row_hash in keyless)
        _die(
            f"cannot revoke '{needle}': no plain key in {_KEYS_FILE} for "
            f"{named}. Restore {_KEYS_FILE} or Delete that row instead - "
            "nothing was changed."
        )

    hit, revoked, published = 0, 0, []
    for item in existing:
        plain = key_map.get(str(item.get("key_hash") or ""), "")
        if not plain:
            published.append(item)      # unmatched, no plain key: keep as-is
            continue
        rebuilt = ledger.LedgerRow.from_dict(item, plain)
        if _matches(item):
            hit += 1
            rebuilt.status = ledger.STATUS_REVOKED
            revoked += 1
        rebuilt.sign(private_key)
        published.append(rebuilt.to_dict())

    if not hit:
        _die(f"no licence matched '{needle}'")

    stamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = ledger.document_payload(published, stamp, private_key.public.key_id)
    document = dict(payload)
    document["signature"] = rsa.sign_b64(private_key, ledger.canonical_json(payload))
    text = ledger.dumps(document)
    _write_local(str(request.get("path") or ""), text)
    return {
        "ok": True,
        "revoked": revoked,
        "document": text,
        "rows": len(published),
    }


def main(argv: Optional[List[str]] = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if not args:
        _die("usage: sign_cli.py generate|revoke|delete <request.json> | version")
    command = args[0].lower()
    if command == "version":
        print(json.dumps({"version": ledger.LEDGER_VERSION, "kind": ledger.LEDGER_KIND}))
        return 0
    if command not in ("generate", "revoke", "delete"):
        _die(f"unknown command '{command}'")
    raw = args[1] if len(args) > 1 else "{}"
    # The request may arrive as inline JSON or as a path to a temp file; the
    # native GUI writes a file, because quoting JSON through CreateProcess
    # argv is fragile.
    if os.path.isfile(raw):
        try:
            with open(raw, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except OSError as exc:
            _die(f"the request file could not be read ({exc})")
    try:
        request = json.loads(raw)
    except Exception as exc:
        _die(f"the request is not valid JSON ({exc})")
    if not isinstance(request, dict):
        _die("the request must be a JSON object")

    if command == "generate":
        result = _cmd_generate(request)
    elif command == "delete":
        result = _cmd_delete(request)
    else:
        result = _cmd_revoke(request)
    # UTF-8 straight to stdout so the C side can read it byte for byte.
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
