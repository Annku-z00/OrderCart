"""
whatsapp/neonize_store.py
=========================

Local, fast WhatsApp store backed by two SQLite files in ``state/``.

WAHA used to be the only source of truth: every run asked a Docker container
for the chat list and the recent messages, then downloaded each screenshot
over HTTP.  With ``neonize`` the WhatsApp multidevice protocol runs in-process
through a native core, and the useful data arrives as **events**:
``HistorySyncEv`` (the synced conversations and their messages) and
``MessageEv`` (every live message).  This module writes those events into

* ``state/wa_session.db`` — the account/session registry, the chat list and
  the address book (names are what the internal ids are matched against);
* ``state/wa_messages.db`` — one row per message, including the serialized
  ``waE2E`` protobuf blob that makes an on-demand media download possible.

Both files run in **WAL** mode so the event callbacks (which arrive on the
neonize worker thread) can write while the scan workers read.

The store deliberately keeps a *provider-shaped* view: chats come back as
plain dicts and messages look like WAHA message dicts, so
:class:`core.orchestrator.Orchestrator` and its whole fake-based test suite
keep working unchanged.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: A word token, used to turn the relaxed whole-word match into a dictionary
#: lookup instead of a regex scan over every chat name (see
#: :class:`ChatLookupIndex`).  ``\w`` matches the same characters the old
#: ``(?<!\w)target(?!\w)`` regex did.
_TOKEN_RE = re.compile(r"\w+")


def _normalize_match_text(value: Any) -> str:
    """Case-fold and collapse whitespace before matching names.

    WhatsApp synced names carry irregular spaces (``"3359   .4329"``), tabs
    and mixed case.  The old index lowered each name but kept the raw spacing,
    so a target typed with a different run of spaces could miss an otherwise
    valid chat/contact.  One helper keeps the target, chat names and contact
    names byte-for-byte consistent in both exact and token indexes.
    """
    return " ".join(str(value or "").split()).casefold()

#: File names inside ``state/`` (the task contract).
SESSION_DB = "wa_session.db"
MESSAGES_DB = "wa_messages.db"

#: neonize keeps its own paired-device database next to ours; one file per
#: WhatsApp account.  It holds the cryptographic session, never plain chats.
NEONIZE_SUBDIR = "neonize"

#: Paired-device files Windows sometimes refuses to unlink while the Go client
#: still holds them open.  neonize has no public "close store" call, so the
#: removal flow records those paths here and this file is replayed on the next
#: start, before any session opens the database again.
PENDING_DELETIONS_FILE = ".pending-deletions.json"
_PENDING_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _safe_name(name: str) -> str:
    """A file-system safe form of an account/session name."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name or "").strip())
    return safe or "default"


def account_name_key(name: str) -> str:
    """Duplicate-check key: Windows file names are case-insensitive."""
    return _safe_name(name).casefold()


def _db_stem(account: str) -> str:
    """Collision-free stem: sanitised name plus a hash of the raw name."""
    raw = str(account or "").strip() or "default"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"{_safe_name(raw)}-{digest}"


def state_db_path(state_dir: str, filename: str) -> str:
    """Absolute path of one of the store files (creates ``state/``)."""
    directory = os.path.abspath(str(state_dir or "state"))
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, filename)


def legacy_neonize_db_path(state_dir: str, account: str) -> str:
    """The old, collision-prone path (kept only for one-time migration)."""
    directory = os.path.join(os.path.abspath(str(state_dir or "state")), NEONIZE_SUBDIR)
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, _safe_name(account) + ".db")


def neonize_db_path(state_dir: str, account: str) -> str:
    """Where neonize keeps the *paired device* database for one account."""
    directory = os.path.join(os.path.abspath(str(state_dir or "state")), NEONIZE_SUBDIR)
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, _db_stem(account) + ".db")


def migrate_legacy_neonize_dbs(
    state_dir: str,
    accounts: Iterable[Any],
    log: Optional[logging.Logger] = None,
) -> None:
    """Move unambiguous legacy ``{safe}.db`` files to hashed names.

    Idempotent: an existing hashed file is never overwritten.  Ambiguous
    legacy names (two configured accounts sanitising to the same file) are
    left alone rather than handed to the wrong account.  ``-wal`` and ``-shm``
    siblings move with the main file, and a failed move is rolled back.
    """
    directory = os.path.join(os.path.abspath(str(state_dir or "state")), NEONIZE_SUBDIR)
    names: List[str] = []
    for item in accounts or []:
        name = item.get("name") if isinstance(item, dict) else item
        name = str(name or "").strip()
        if name and name not in names:
            names.append(name)
    grouped: Dict[str, List[str]] = {}
    for name in names:
        legacy = os.path.join(directory, _safe_name(name) + ".db")
        grouped.setdefault(os.path.normcase(os.path.abspath(legacy)), []).append(name)
    active = log or logger
    for legacy, owners in grouped.items():
        if not os.path.exists(legacy):
            continue
        if len(owners) != 1:
            active.warning(
                "neonize: legacy session file %s is shared by %d accounts (%s); "
                "leaving it untouched",
                legacy, len(owners), ", ".join(owners),
            )
            continue
        target = os.path.join(directory, _db_stem(owners[0]) + ".db")
        suffixes = ("", "-wal", "-shm")
        if any(os.path.exists(target + suffix) for suffix in suffixes):
            continue
        moved: List[Tuple[str, str]] = []
        try:
            for suffix in suffixes:
                src = legacy + suffix
                if os.path.exists(src):
                    os.replace(src, target + suffix)
                    moved.append((src, target + suffix))
        except OSError as exc:
            for src, dst in reversed(moved):
                try:
                    os.replace(dst, src)
                except OSError:  # pragma: no cover - best effort rollback
                    pass
            active.warning(
                "neonize: could not migrate legacy session file %s to %s: %s",
                legacy, target, exc,
            )
            continue
        if moved:
            active.info("neonize: migrated legacy session file %s to %s", legacy, target)


def pending_deletions_path(state_dir: str) -> str:
    """The small JSON journal of paired-device files left for next start."""
    return os.path.join(
        os.path.abspath(str(state_dir or "state")),
        NEONIZE_SUBDIR,
        PENDING_DELETIONS_FILE,
    )


def _is_session_file(state_dir: str, path: str) -> bool:
    """Only ever clean up ``state/neonize/<account>.db{-wal,-shm}`` files."""
    directory = os.path.normcase(os.path.abspath(os.path.join(
        os.path.abspath(str(state_dir or "state")), NEONIZE_SUBDIR
    )))
    try:
        candidate = os.path.normcase(os.path.abspath(str(path)))
        if os.path.commonpath([directory, candidate]) != directory:
            return False
    except (ValueError, OSError):
        return False
    name = os.path.basename(candidate)
    return name.endswith((".db", ".db-wal", ".db-shm"))


def queue_session_file_deletions(
    state_dir: str, paths: Iterable[str], log: Optional[logging.Logger] = None
) -> bool:
    """Remember files that could not be unlinked on Windows right now.

    The journal is written atomically and merged with earlier entries, so two
    removals in one session cannot lose one another's cleanup.  Returns False
    only when there was nothing valid to record or the journal could not be
    written; callers must then treat the removal as failed rather than claiming
    a stale credential file will disappear later.
    """
    directory = os.path.dirname(pending_deletions_path(state_dir))
    os.makedirs(directory, exist_ok=True)
    path = pending_deletions_path(state_dir)
    active = log or logger
    with _PENDING_LOCK:
        stored: List[str] = []
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                raw = data.get("paths") if isinstance(data, dict) else None
                if isinstance(raw, list):
                    stored = [str(item) for item in raw if isinstance(item, str)]
            except (OSError, ValueError) as exc:
                active.warning("neonize: ignoring broken cleanup journal %s: %s", path, exc)
        wanted: List[str] = []
        for item in list(stored) + [str(p) for p in paths or []]:
            candidate = os.path.abspath(item)
            if _is_session_file(state_dir, candidate) and candidate not in wanted:
                wanted.append(candidate)
        if not wanted:
            return False
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"paths": wanted}, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError as exc:
            active.warning("neonize: could not record session cleanup: %s", exc)
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False
        return True


def _pending_entries(state_dir: str) -> List[str]:
    """The journaled paths, or ``[]`` when there is no journal."""
    path = pending_deletions_path(state_dir)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    raw = data.get("paths") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if isinstance(item, str)]


def session_is_pending_deletion(state_dir: str, account: str) -> bool:
    """True while this account's paired-device file waits for the next start.

    A removal whose unlink was blocked on Windows must not be undone by a QR
    poll (or an Add with the same name) that opens the stale database again —
    that new handle is exactly what keeps the old credential alive.
    """
    target = os.path.normcase(os.path.abspath(neonize_db_path(state_dir, account)))
    for item in _pending_entries(state_dir):
        candidate = os.path.normcase(os.path.abspath(item))
        if candidate == target or candidate.startswith(target + "-"):
            return True
    return False


def purge_pending_session_deletions(
    state_dir: str, log: Optional[logging.Logger] = None
) -> int:
    """Delete queued paired-device files at start-up, before any client opens.

    Called by :class:`main_web.Api` while no neonize session exists yet — that
    is the only moment a Windows handle cannot block the unlink.  Files that
    are still locked stay in the journal for the next start.
    """
    path = pending_deletions_path(state_dir)
    if not os.path.isfile(path):
        return 0
    active = log or logger
    with _PENDING_LOCK:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            raw = data.get("paths") if isinstance(data, dict) else None
            entries = [str(item) for item in raw if isinstance(item, str)] \
                if isinstance(raw, list) else []
        except (OSError, ValueError):
            try:
                os.remove(path)
            except OSError:
                pass
            return 0
        failed: List[str] = []
        removed = 0
        for item in entries:
            if not _is_session_file(state_dir, item):
                continue
            try:
                os.remove(item)
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                failed.append(item)
                active.warning("neonize: deferred cleanup of %s failed: %s", item, exc)
        if failed:
            try:
                with open(path + ".tmp", "w", encoding="utf-8") as fh:
                    json.dump({"paths": failed}, fh, ensure_ascii=False, indent=2)
                os.replace(path + ".tmp", path)
            except OSError:  # pragma: no cover - leave the old journal in place
                pass
            return removed
        try:
            os.remove(path)
        except OSError:  # pragma: no cover - a stale empty journal is harmless
            pass
        return removed


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _jid_string(jid: Any) -> str:
    """``JID`` protobuf -> ``user@server`` (empty when absent)."""
    if jid is None:
        return ""
    if isinstance(jid, (str, bytes)):
        return jid.decode("utf-8", "replace") if isinstance(jid, bytes) else str(jid)
    try:  # neonize JID objects expose User / Server
        user = str(getattr(jid, "User", "") or "")
        server = str(getattr(jid, "Server", "") or "")
        device = int(getattr(jid, "Device", 0) or 0)
        if device:
            user = f"{user}:{device}"
        if user and server:
            return f"{user}@{server}"
        return user or server
    except Exception:  # pragma: no cover - defensive
        return str(jid)


def _is_group_jid(jid: str) -> bool:
    return str(jid or "").lower().endswith("@g.us") or str(jid or "").lower().endswith("@newsletter")


def _message_context(message: Any) -> Any:
    """The ``ContextInfo`` of an e2e message payload.

    ``waE2E.Message`` itself has no ``contextInfo`` — it lives on the inner
    payload (``extendedTextMessage``, ``imageMessage``, ...), so the first
    populated oneof field that carries one wins.
    """
    if message is None:
        return None
    try:
        fields = list(message.ListFields())
    except Exception:
        return None
    for item in fields:
        # upb returns ``(FieldDescriptor, value)`` tuples.
        name = item[0].name if isinstance(item, tuple) else getattr(item, "name", "")
        value = item[1] if isinstance(item, tuple) else getattr(message, name, None)
        if value is None:
            continue
        context = getattr(value, "contextInfo", None)
        if context is not None:
            return context
    return None


# ---------------------------------------------------------------------------
# e2e message description (imports neonize lazily so startup stays light)
# ---------------------------------------------------------------------------

#: ``ProtocolMessage.Type`` value that carries a re-issued (edited) message.
#: An edited *picture* arrives as ``protocolMessage{type: MESSAGE_EDIT,
#: editedMessage{imageMessage{…}}}`` — the real image sits one level down,
#: so a top-level-only classifier would file it as plain text and never OCR
#: it (chat 1935, message ``AC0BF76B…``, caption "Order ID").
_MESSAGE_EDIT = 14


def _payload_of(message: Any) -> Any:
    """The inner ``waE2E.Message`` a wrapper field hides, else ``message``.

    WhatsApp re-issues and hides content behind three envelopes, each of
    which stores a whole nested ``Message``:

    * ``protocolMessage`` with ``type == MESSAGE_EDIT`` → ``editedMessage``
      (an edited message; the only case that changes media classification);
    * ``ephemeralMessage`` / ``viewOnceMessage`` / ``viewOnceMessageV2``
      (disappearing / once-only wrappers).

    Recursing folds any nesting (an edited disappearing picture) down to the
    message that actually carries ``imageMessage`` / ``documentMessage`` / …
    """
    seen: set = set()
    current = message
    while current is not None:
        obj_id = id(current)
        if obj_id in seen:  # pragma: no cover - defensive cycle guard
            break
        seen.add(obj_id)
        try:
            if current.HasField("protocolMessage"):
                proto_msg = current.protocolMessage
                if int(getattr(proto_msg, "type", 0) or 0) == _MESSAGE_EDIT \
                        and proto_msg.HasField("editedMessage"):
                    current = proto_msg.editedMessage
                    continue
            for wrapper in ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2"):
                # An unset message field returns an empty default (not None),
                # so HasField — not a None check — is the reliable signal.
                if current.HasField(wrapper):
                    current = getattr(current, wrapper)
                    break
            else:
                break
        except Exception:  # pragma: no cover - defensive
            break
    return current


def unwrap_edited_message(message: Any) -> Any:
    """Return the message whose media ``download_any`` can actually fetch.

    ``whatsmeow``'s ``DownloadAny`` only inspects the **top-level**
    ``imageMessage`` / ``documentMessage`` / … fields of the ``Message`` it is
    handed.  An edited picture arrives as
    ``protocolMessage{type: MESSAGE_EDIT, editedMessage{imageMessage{…}}}``,
    so the media sits one level down and a download against the raw envelope
    finds nothing.  When the envelope is an EDIT we hand back the inner
    message (which carries the ``imageMessage`` at its top level, media key
    and all); any other message is returned unchanged.
    """
    try:
        if message.HasField("protocolMessage"):
            proto_msg = message.protocolMessage
            if int(getattr(proto_msg, "type", 0) or 0) == _MESSAGE_EDIT \
                    and proto_msg.HasField("editedMessage"):
                return proto_msg.editedMessage
    except Exception:  # pragma: no cover - defensive
        pass
    return message


def describe_e2e_message(message: Any) -> Dict[str, Any]:
    """Reduce a ``waE2E.Message`` protobuf to the columns we persist.

    Returns ``{"msg_type", "text", "mimetype", "file_length", "proto"}``.
    ``proto`` is the serialized message — exactly what
    ``NewClient.download_any`` wants, so a download never needs the network
    metadata again.

    Classification reads through the EDIT / ephemeral / view-once envelopes
    (:func:`_payload_of`) so an edited picture is still filed as ``image``,
    but ``proto`` always stays the **full original** message — the download
    path needs the whole envelope (and its ``messageContextInfo``) to fetch
    the media, and unwrapping it there is done separately in
    :mod:`whatsapp.neonize_client`.
    """
    info: Dict[str, Any] = {
        "msg_type": "text",
        "text": "",
        "mimetype": "",
        "file_length": 0,
        "proto": b"",
    }
    if message is None:
        return info
    try:
        info["proto"] = message.SerializeToString()
    except Exception:  # pragma: no cover - defensive
        info["proto"] = b""

    # Classify the real payload, not the envelope that may hide it.
    message = _payload_of(message)

    try:
        if getattr(message, "conversation", ""):
            info["msg_type"] = "text"
            info["text"] = str(message.conversation)
            return info
    except Exception:  # pragma: no cover
        pass

    fields = {
        "extendedTextMessage": ("text", None),
        "imageMessage": ("image", "image/jpeg"),
        "videoMessage": ("video", "video/mp4"),
        "audioMessage": ("audio", "audio/ogg"),
        "documentMessage": ("document", ""),
        "stickerMessage": ("sticker", "image/webp"),
        "contactMessage": ("contact", None),
        "locationMessage": ("location", None),
        "liveLocationMessage": ("liveLocation", None),
        "pollCreationMessage": ("poll", None),
    }
    for field_name, (msg_type, default_mime) in fields.items():
        try:
            value = getattr(message, field_name, None)
        except Exception:  # pragma: no cover
            value = None
        if value is None:
            continue
        # A protobuf message field is always present on the parent; the
        # reliable signal is whether it carries any field at all.
        try:
            present = bool(value.ListFields())
        except Exception:
            present = bool(value)
        if not present:
            continue
        info["msg_type"] = msg_type
        if field_name == "extendedTextMessage":
            info["text"] = str(getattr(value, "text", "") or "")
        elif field_name in ("imageMessage", "videoMessage", "documentMessage", "audioMessage"):
            info["text"] = str(getattr(value, "caption", "") or "")
            mime = str(getattr(value, "mimetype", "") or "") or (default_mime or "")
            info["mimetype"] = mime
            try:
                info["file_length"] = int(getattr(value, "fileLength", 0) or 0)
            except Exception:
                info["file_length"] = 0
        break
    return info


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

_SCHEMA_SESSION = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS accounts (
    account      TEXT PRIMARY KEY,
    jid          TEXT DEFAULT '',
    push_name    TEXT DEFAULT '',
    status       TEXT DEFAULT 'DISCONNECTED',
    initialized  INTEGER DEFAULT 0,
    last_qr_at   TEXT DEFAULT '',
    last_seen_at TEXT DEFAULT '',
    updated_at   TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS chats (
    account         TEXT NOT NULL,
    jid             TEXT NOT NULL,
    name            TEXT DEFAULT '',
    display_name    TEXT DEFAULT '',
    push_name       TEXT DEFAULT '',
    contact_jid     TEXT DEFAULT '',
    contact_name    TEXT DEFAULT '',
    is_group        INTEGER DEFAULT 0,
    last_message_ts INTEGER DEFAULT 0,
    updated_at      TEXT DEFAULT '',
    PRIMARY KEY (account, jid)
);
CREATE INDEX IF NOT EXISTS idx_chats_name ON chats(account, name);
CREATE INDEX IF NOT EXISTS idx_chats_display ON chats(account, display_name);
CREATE TABLE IF NOT EXISTS contacts (
    account    TEXT NOT NULL,
    jid        TEXT NOT NULL,
    name       TEXT DEFAULT '',
    first_name TEXT DEFAULT '',
    full_name  TEXT DEFAULT '',
    push_name  TEXT DEFAULT '',
    updated_at TEXT DEFAULT '',
    PRIMARY KEY (account, jid)
);
CREATE TABLE IF NOT EXISTS lid_map (
    account    TEXT NOT NULL,
    lid_jid    TEXT NOT NULL,
    pn_jid     TEXT NOT NULL,
    updated_at TEXT DEFAULT '',
    PRIMARY KEY (account, lid_jid)
);
CREATE INDEX IF NOT EXISTS idx_lid_map_pn ON lid_map(account, pn_jid);
"""

_SCHEMA_MESSAGES = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    account        TEXT NOT NULL,
    chat_jid       TEXT NOT NULL,
    message_id     TEXT NOT NULL,
    sender_jid     TEXT DEFAULT '',
    from_me        INTEGER DEFAULT 0,
    timestamp      INTEGER DEFAULT 0,
    msg_type       TEXT DEFAULT 'text',
    text           TEXT DEFAULT '',
    mimetype       TEXT DEFAULT '',
    file_length    INTEGER DEFAULT 0,
    proto          BLOB,
    quoted_for     TEXT DEFAULT '',
    updated_at     TEXT DEFAULT '',
    PRIMARY KEY (account, chat_jid, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts
    ON messages(account, chat_jid, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_quoted
    ON messages(account, chat_jid, quoted_for);
"""


@dataclass(frozen=True)
class ChatLookupIndex:
    """Immutable snapshot of everything a chat-name lookup needs.

    Built **once per run** by :meth:`NeonizeStore.prepare_chat_lookup` (and on
    demand when :meth:`NeonizeStore.find_chat` is called outside a run), then
    read by every scan worker.  The old lookup re-read the chat/contact tables
    and ran one ``lid_map`` query **per chat** on every internal id; with
    ~5,000 chats that cost ~17 s per id.  The snapshot turns the same work into
    dictionary lookups: the alias table is loaded in one query, the enriched
    chat list is built once, and the exact/relaxed name matches are pre-indexed.

    ``live`` holds the positions of chats that hold at least one message (under
    their own JID or any alias).  A lookup searches those first, then falls
    back to the full list, so a chat that only carries messages under an alias
    JID still resolves exactly as it did before.
    """

    account: str
    chats: Tuple[Dict[str, Any], ...]
    chat_jids: frozenset
    names: Tuple[Tuple[str, ...], ...]
    exact: Dict[str, Tuple[int, ...]]
    tokens: Dict[str, Tuple[int, ...]]
    live: frozenset
    aliases: Dict[str, Tuple[str, ...]]
    message_counts: Dict[str, int]
    contacts: Tuple[Dict[str, Any], ...]
    contact_names: Tuple[Tuple[str, ...], ...]
    contact_exact: Dict[str, Tuple[int, ...]]
    contact_tokens: Dict[str, Tuple[int, ...]]


class NeonizeStore:
    """Thread-safe SQLite persistence for neonize sessions and history.

    One instance owns both files; every public method takes the same
    ``RLock`` so the neonize worker thread (events) and the four scan workers
    (reads) never interleave a transaction.
    """

    def __init__(self, state_dir: str = "state", log: Optional[logging.Logger] = None):
        self.state_dir = os.path.abspath(str(state_dir or "state"))
        os.makedirs(self.state_dir, exist_ok=True)
        self.log = log or logger
        self._lock = threading.RLock()
        self._session: Optional[sqlite3.Connection] = None
        self._messages: Optional[sqlite3.Connection] = None
        # LID -> phone-number aliases are loaded from the paired-device DB
        # once a minute, not once per lookup.
        self._lid_imported_at: Dict[str, float] = {}
        #: In-memory ``jid -> alias JIDs`` map, rebuilt only when the
        #: ``lid_map`` table changes (one query, not one per chat).
        self._alias_cache: Dict[str, Tuple[int, Dict[str, Tuple[str, ...]]]] = {}
        #: Monotonic counter bumped on every ``lid_map`` write.
        self._lid_map_version: Dict[str, int] = {}
        #: Per-run immutable lookup snapshots (see :class:`ChatLookupIndex`).
        self._run_index: Dict[str, ChatLookupIndex] = {}
        self._init_dbs()

    # -- connections -----------------------------------------------------
    def _connect(self, path: str) -> sqlite3.Connection:
        conn = sqlite3.connect(path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _init_dbs(self) -> None:
        with self._lock:
            session_path = state_db_path(self.state_dir, SESSION_DB)
            messages_path = state_db_path(self.state_dir, MESSAGES_DB)
            self._session = self._connect(session_path)
            self._session.executescript(_SCHEMA_SESSION)
            self._session.commit()
            self._messages = self._connect(messages_path)
            self._messages.executescript(_SCHEMA_MESSAGES)
            self._messages.commit()
            self._backfill_edited_media()

    def _backfill_edited_media(self) -> None:
        """Re-classify already-synced EDIT-wrapped media, one time.

        Before the classifier unwrapped ``protocolMessage.editedMessage`` an
        edited *picture* was filed as ``msg_type='text'`` and so was never
        OCR'd (chat 1935).  Those rows already carry the full proto blob, so
        re-describing them under the fixed classifier promotes them to
        ``image`` without a re-sync.  Guarded by a ``meta`` flag so it is a
        genuine one-shot per database and a no-op on every later start.
        """
        assert self._messages is not None
        try:
            done = self.get_meta("messages", "edited_media_backfill")
        except Exception:  # pragma: no cover - defensive
            done = None
        if done:
            return
        try:
            from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
        except Exception:  # pragma: no cover - neonize optional at import
            return
        promoted = 0
        try:
            rows = self._messages.execute(
                "SELECT account, chat_jid, message_id, proto FROM messages "
                "WHERE msg_type='text' AND proto IS NOT NULL AND length(proto)>0"
            ).fetchall()
            updates: List[Tuple[Any, ...]] = []
            for row in rows:
                try:
                    message = Message.FromString(bytes(row["proto"]))
                except Exception:
                    continue
                desc = describe_e2e_message(message)
                if desc["msg_type"] == "text":
                    continue
                updates.append(
                    (
                        desc["msg_type"], desc["text"], desc["mimetype"],
                        desc["file_length"], row["account"], row["chat_jid"],
                        row["message_id"],
                    )
                )
            if updates:
                with self._lock:
                    self._messages.executemany(
                        "UPDATE messages SET msg_type=?, text=?, mimetype=?, "
                        "file_length=? WHERE account=? AND chat_jid=? AND message_id=?",
                        updates,
                    )
                    self._messages.commit()
                promoted = len(updates)
        except Exception as exc:  # pragma: no cover - defensive
            self.log.warning("neonize: edited-media backfill failed: %s", exc)
            return
        try:
            self.set_meta("messages", "edited_media_backfill", "1")
        except Exception:  # pragma: no cover - defensive
            pass
        if promoted:
            self.log.info(
                "neonize: promoted %d edited media message(s) to a real type", promoted
            )

    def close(self) -> None:
        with self._lock:
            for conn in (self._session, self._messages):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._session = None
            self._messages = None

    # -- meta ------------------------------------------------------------
    def set_meta(self, db: str, key: str, value: str) -> None:
        conn = self._session if db == "session" else self._messages
        with self._lock:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            conn.commit()

    def get_meta(self, db: str, key: str, default: str = "") -> str:
        conn = self._session if db == "session" else self._messages
        with self._lock:
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key=?", (key,)
                ).fetchone()
            except sqlite3.Error:
                return default
        return str(row["value"]) if row is not None else default

    # -- accounts --------------------------------------------------------
    def upsert_account(
        self,
        account: str,
        *,
        jid: str = "",
        push_name: str = "",
        status: str = "",
        initialized: Optional[int] = None,
        last_qr_at: str = "",
        last_seen_at: str = "",
    ) -> None:
        account = str(account or "default")
        with self._lock:
            row = self._session.execute(
                "SELECT * FROM accounts WHERE account=?", (account,)
            ).fetchone()
            current = dict(row) if row is not None else {}
            values = {
                "jid": jid or str(current.get("jid") or ""),
                "push_name": push_name or str(current.get("push_name") or ""),
                "status": status or str(current.get("status") or "DISCONNECTED"),
                "initialized": (
                    current.get("initialized", 0) if initialized is None else int(initialized)
                ),
                "last_qr_at": last_qr_at or str(current.get("last_qr_at") or ""),
                "last_seen_at": last_seen_at or str(current.get("last_seen_at") or ""),
                "updated_at": _now(),
            }
            self._session.execute(
                """
                INSERT INTO accounts
                    (account, jid, push_name, status, initialized,
                     last_qr_at, last_seen_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    jid=excluded.jid, push_name=excluded.push_name,
                    status=excluded.status, initialized=excluded.initialized,
                    last_qr_at=excluded.last_qr_at,
                    last_seen_at=excluded.last_seen_at,
                    updated_at=excluded.updated_at
                """,
                (
                    account, values["jid"], values["push_name"], values["status"],
                    values["initialized"], values["last_qr_at"],
                    values["last_seen_at"], values["updated_at"],
                ),
            )
            self._session.commit()

    def get_account(self, account: str) -> Dict[str, Any]:
        with self._lock:
            row = self._session.execute(
                "SELECT * FROM accounts WHERE account=?", (str(account or "default"),)
            ).fetchone()
        return dict(row) if row is not None else {}

    def list_accounts(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._session.execute(
                "SELECT * FROM accounts ORDER BY account"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_account(self, account: str) -> bool:
        """Forget one account and every cached row that belongs to it.

        Used by **Remove** in Settings → Accounts: the paired-device database is
        deleted by :mod:`whatsapp.neonize_client`, while this clears the chat /
        contact / message rows the scan would otherwise keep serving.  Returns
        ``True`` when anything was removed, so a re-added account starts with a
        clean local store.
        """
        account = str(account or "default")
        removed = 0
        with self._lock:
            if self._session is not None:
                for table in ("accounts", "chats", "contacts", "lid_map"):
                    cur = self._session.execute(
                        f"DELETE FROM {table} WHERE account=?", (account,)
                    )
                    removed += max(0, cur.rowcount or 0)
                self._session.commit()
            if self._messages is not None:
                cur = self._messages.execute(
                    "DELETE FROM messages WHERE account=?", (account,)
                )
                removed += max(0, cur.rowcount or 0)
                self._messages.commit()
            # Every cached view of this account is now stale.
            self._bump_lid_map_locked(account)
            self._alias_cache.pop(account, None)
            self._run_index.pop(account, None)
        return removed > 0

    # -- chats -----------------------------------------------------------
    def upsert_chat(
        self,
        account: str,
        jid: str,
        *,
        name: str = "",
        display_name: str = "",
        push_name: str = "",
        contact_jid: str = "",
        contact_name: str = "",
        is_group: bool = False,
        last_message_ts: int = 0,
    ) -> None:
        account = str(account or "default")
        jid = str(jid or "").strip()
        if not jid:
            return
        with self._lock:
            row = self._session.execute(
                "SELECT * FROM chats WHERE account=? AND jid=?", (account, jid)
            ).fetchone()
            current = dict(row) if row is not None else {}
            is_group_int = 1 if (is_group or _is_group_jid(jid)) else 0

            def _pick(new: str, old: Any) -> str:
                new = str(new or "").strip()
                return new if new else str(old or "").strip()

            values = {
                "name": _pick(name, current.get("name")),
                "display_name": _pick(display_name, current.get("display_name")),
                "push_name": _pick(push_name, current.get("push_name")),
                "contact_jid": _pick(contact_jid, current.get("contact_jid")),
                "contact_name": _pick(contact_name, current.get("contact_name")),
                "is_group": (
                    is_group_int if row is None
                    else (is_group_int or int(current.get("is_group") or 0))
                ),
                "last_message_ts": max(
                    int(last_message_ts or 0),
                    int(current.get("last_message_ts") or 0),
                ),
                "updated_at": _now(),
            }
            self._session.execute(
                """
                INSERT INTO chats
                    (account, jid, name, display_name, push_name, contact_jid,
                     contact_name, is_group, last_message_ts, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, jid) DO UPDATE SET
                    name=excluded.name, display_name=excluded.display_name,
                    push_name=excluded.push_name, contact_jid=excluded.contact_jid,
                    contact_name=excluded.contact_name, is_group=excluded.is_group,
                    last_message_ts=excluded.last_message_ts,
                    updated_at=excluded.updated_at
                """,
                (
                    account, jid, values["name"], values["display_name"],
                    values["push_name"], values["contact_jid"],
                    values["contact_name"], values["is_group"],
                    values["last_message_ts"], values["updated_at"],
                ),
            )
            self._session.commit()

    def list_chats(self, account: str, include_groups: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._session.execute(
                "SELECT * FROM chats WHERE account=? ORDER BY last_message_ts DESC, jid",
                (str(account or "default"),),
            ).fetchall()
        chats = [dict(r) for r in rows]
        if not include_groups:
            chats = [c for c in chats if not int(c.get("is_group") or 0)]
        return chats

    # -- contacts --------------------------------------------------------
    def upsert_contact(
        self,
        account: str,
        jid: str,
        *,
        name: str = "",
        first_name: str = "",
        full_name: str = "",
        push_name: str = "",
    ) -> None:
        account = str(account or "default")
        jid = str(jid or "").strip()
        if not jid:
            return
        with self._lock:
            row = self._session.execute(
                "SELECT * FROM contacts WHERE account=? AND jid=?", (account, jid)
            ).fetchone()
            current = dict(row) if row is not None else {}

            def _pick(new: str, old: Any) -> str:
                new = str(new or "").strip()
                return new if new else str(old or "").strip()

            self._session.execute(
                """
                INSERT INTO contacts
                    (account, jid, name, first_name, full_name, push_name, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, jid) DO UPDATE SET
                    name=excluded.name, first_name=excluded.first_name,
                    full_name=excluded.full_name, push_name=excluded.push_name,
                    updated_at=excluded.updated_at
                """,
                (
                    account, jid,
                    _pick(name, current.get("name")),
                    _pick(first_name, current.get("first_name")),
                    _pick(full_name, current.get("full_name")),
                    _pick(push_name, current.get("push_name")),
                    _now(),
                ),
            )
            self._session.commit()

    def replace_contacts(self, account: str, entries: List[Dict[str, str]]) -> int:
        """Make the account's contact rows exactly ``entries`` (one commit).

        ``entries`` items are dicts with ``jid`` plus optional ``name``,
        ``first_name``, ``full_name``, ``push_name``.  The account's previous
        rows are deleted and the new ones inserted in a single transaction —
        this both purges stale groups/broadcasts/channels and avoids the
        per-row ``COMMIT`` that made a full sync write one WAL frame per
        contact.  Existing fields survive an empty incoming value (same
        ``_pick`` semantics as :meth:`upsert_contact`).  An empty ``entries``
        list is a no-op, so a fresh link that has not delivered the address
        book yet cannot wipe a populated one.
        """
        rows = []
        for entry in entries or []:
            jid = str(entry.get("jid") or "").strip()
            if not jid:
                continue
            rows.append((
                str(account or "default"), jid,
                str(entry.get("name") or "").strip(),
                str(entry.get("first_name") or "").strip(),
                str(entry.get("full_name") or "").strip(),
                str(entry.get("push_name") or "").strip(),
                _now(),
            ))
        if not rows:
            return self.contacts_count(account)
        with self._lock:
            # Upsert first so COALESCE keeps existing fields on a transient
            # partial sync (same ``_pick`` semantics as ``upsert_contact``)…
            self._session.executemany(
                """
                INSERT INTO contacts
                    (account, jid, name, first_name, full_name, push_name, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, jid) DO UPDATE SET
                    name=COALESCE(NULLIF(excluded.name,''), contacts.name),
                    first_name=COALESCE(NULLIF(excluded.first_name,''), contacts.first_name),
                    full_name=COALESCE(NULLIF(excluded.full_name,''), contacts.full_name),
                    push_name=COALESCE(NULLIF(excluded.push_name,''), contacts.push_name),
                    updated_at=excluded.updated_at
                """,
                rows,
            )
            # …then purge every row not in the fresh saved book (groups,
            # broadcasts, channels, unsaved partners left by earlier runs).
            # A temp table avoids the SQLite bound-variable limit on NOT IN.
            self._session.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _keep_jids (jid TEXT PRIMARY KEY)"
            )
            self._session.execute("DELETE FROM _keep_jids")
            self._session.executemany(
                "INSERT OR IGNORE INTO _keep_jids(jid) VALUES (?)",
                [(r[1],) for r in rows],
            )
            self._session.execute(
                "DELETE FROM contacts WHERE account=? AND jid NOT IN "
                "(SELECT jid FROM _keep_jids)",
                (str(account or "default"),),
            )
            self._session.commit()
        return len(rows)

    def _set_contact_pushname(self, account: str, jid: str, push_name: str) -> None:
        """Fill ``push_name`` on an existing saved contact; never insert.

        History-sync pushnames arrive for every chat partner, but the address
        book is the only source of names OrderCart matches ids against, so an
        unsaved partner (a group member, a random channel) must not create a
        row here — that is how groups/broadcasts used to re-enter the store
        after a sync.
        """
        with self._lock:
            self._session.execute(
                "UPDATE contacts SET push_name=? WHERE account=? AND jid=?",
                (
                    str(push_name or "").strip(),
                    str(account or "default"),
                    str(jid or "").strip(),
                ),
            )
            self._session.commit()

    def contacts_count(self, account: str) -> int:
        """How many address-book rows the account has synced so far.

        Zero means the store cannot name any one-to-one chat: an internal id
        only resolves through the address book, so the UI uses this to tell
        the seller the sync is still landing instead of showing ``MISSING``.
        """
        with self._lock:
            row = self._session.execute(
                "SELECT COUNT(*) FROM contacts WHERE account=?",
                (str(account or "default"),),
            ).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def get_contact(self, account: str, jid: str) -> Dict[str, Any]:
        with self._lock:
            row = self._session.execute(
                "SELECT * FROM contacts WHERE account=? AND jid=?",
                (str(account or "default"), str(jid or "")),
            ).fetchone()
        return dict(row) if row is not None else {}

    def contacts_for_jids(self, account: str, jids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        result: Dict[str, Dict[str, Any]] = {}
        for jid in jids or []:
            jid = str(jid or "").strip()
            if not jid:
                continue
            contact = self.get_contact(account, jid)
            if contact:
                result[jid] = contact
        return result

    # -- LID aliases -----------------------------------------------------
    @staticmethod
    def _normalise_lid(jid: str) -> str:
        value = str(jid or "").strip()
        if not value:
            return ""
        return value if "@" in value else value + "@lid"

    @staticmethod
    def _normalise_pn(jid: str) -> str:
        value = str(jid or "").strip()
        if not value:
            return ""
        return value if "@" in value else value + "@s.whatsapp.net"

    def _upsert_lid_mapping_locked(self, account: str, lid: str, pn: str) -> None:
        # Caller holds ``self._lock``.
        self._session.execute(
            """
            INSERT INTO lid_map (account, lid_jid, pn_jid, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(account, lid_jid) DO UPDATE SET
                pn_jid=excluded.pn_jid, updated_at=excluded.updated_at
            """,
            (account, lid, pn, _now()),
        )
        self._bump_lid_map_locked(account)

    def upsert_lid_mapping(self, account: str, lid_jid: str, pn_jid: str) -> None:
        """Remember that one hidden LID and one phone JID are the same person.

        WhatsApp's multidevice history often addresses a direct chat by its
        ``@lid`` while the address book stores the ``@s.whatsapp.net`` JID.
        Without this bridge the saved name is attached to an empty chat and
        the real messages (under the LID) are never read.
        """
        account = str(account or "default")
        lid = self._normalise_lid(lid_jid)
        pn = self._normalise_pn(pn_jid)
        if not lid or not pn:
            return
        with self._lock:
            self._upsert_lid_mapping_locked(account, lid, pn)
            self._session.commit()

    def upsert_lid_mappings(
        self, account: str, mappings: Iterable[Tuple[str, str]]
    ) -> int:
        """Batch form of :meth:`upsert_lid_mapping` (one transaction)."""
        account = str(account or "default")
        rows: List[Tuple[str, str]] = []
        for lid_jid, pn_jid in mappings or []:
            lid = self._normalise_lid(lid_jid)
            pn = self._normalise_pn(pn_jid)
            if lid and pn:
                rows.append((lid, pn))
        if not rows:
            return 0
        with self._lock:
            for lid, pn in rows:
                self._upsert_lid_mapping_locked(account, lid, pn)
            self._session.commit()
        return len(rows)

    def import_lid_mappings(self, account: str, *, force: bool = False) -> int:
        """Copy ``whatsmeow_lid_map`` from the paired-device DB into ours.

        The map is the phone's own LID <-> phone-number table and is already
        populated by the protocol.  Reading it once a minute (or explicitly
        after a contact sync) gives the lookup the alias without an RPC per
        contact.
        """
        account = str(account or "default")
        now = time.time()
        with self._lock:
            last = float(self._lid_imported_at.get(account) or 0.0)
            if not force and now - last < 60.0:
                return 0

            path = neonize_db_path(self.state_dir, account)
            if not os.path.exists(path):
                self._lid_imported_at[account] = now
                return 0

            try:
                source = sqlite3.connect(
                    "file:" + path.replace("\\", "/") + "?mode=ro",
                    uri=True,
                    timeout=5.0,
                )
                try:
                    rows = source.execute(
                        "SELECT lid, pn FROM whatsmeow_lid_map"
                    ).fetchall()
                finally:
                    source.close()
            except sqlite3.Error as exc:
                # A live protocol writer can hold the paired-device DB for a
                # moment; retry on the next lookup rather than caching nothing.
                self.log.debug(
                    "neonize: LID map unavailable for %s: %s", account, exc
                )
                return 0

            written = 0
            for row in rows:
                lid = self._normalise_lid(row[0])
                pn = self._normalise_pn(row[1])
                if not lid or not pn:
                    continue
                self._session.execute(
                    """
                    INSERT INTO lid_map (account, lid_jid, pn_jid, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(account, lid_jid) DO UPDATE SET
                        pn_jid=excluded.pn_jid, updated_at=excluded.updated_at
                    """,
                    (account, lid, pn, _now()),
                )
                written += 1
            self._session.commit()
            if written:
                self._bump_lid_map_locked(account)
            self._lid_imported_at[account] = now
            if written:
                self.log.debug(
                    "neonize: imported %d LID mappings for %s", written, account
                )
            return written

    def _bump_lid_map_locked(self, account: str) -> None:
        """Invalidate the in-memory alias map for ``account`` (caller holds lock)."""
        account = str(account or "default")
        self._lid_map_version[account] = int(self._lid_map_version.get(account, 0)) + 1

    def _lid_alias_map_locked(self, account: str) -> Dict[str, Tuple[str, ...]]:
        """Return ``jid -> (jid, alias JIDs…)`` from **one** ``lid_map`` query.

        The result mirrors the old per-chat query exactly: the requested JID
        comes first, followed by the row's LID and phone JID (de-duplicated)
        in ``lid_map`` insertion order.  The map is cached until a write bumps
        :attr:`_lid_map_version`, so a lookup no longer runs 5,000 queries.
        """
        account = str(account or "default")
        version = int(self._lid_map_version.get(account, 0))
        cached = self._alias_cache.get(account)
        if cached is not None and cached[0] == version:
            return cached[1]

        rows = self._session.execute(
            "SELECT lid_jid, pn_jid FROM lid_map WHERE account=? ORDER BY rowid",
            (account,),
        ).fetchall()
        mapping: Dict[str, List[str]] = {}
        for row in rows:
            lid = str(row["lid_jid"] or "").strip()
            pn = str(row["pn_jid"] or "").strip()
            if not lid or not pn:
                continue
            for key in (lid, pn):
                bucket = mapping.get(key)
                if bucket is None:
                    bucket = mapping[key] = [key]
                for value in (lid, pn):
                    if value not in bucket:
                        bucket.append(value)
        frozen = {key: tuple(values) for key, values in mapping.items()}
        self._alias_cache[account] = (version, frozen)
        return frozen

    def _alias_jids_locked(self, account: str, jid: str) -> List[str]:
        jid = str(jid or "").strip()
        if not jid:
            return []
        return list(self._lid_alias_map_locked(account).get(jid, (jid,)))

    def _alias_jids(self, account: str, jid: str) -> List[str]:
        with self._lock:
            return self._alias_jids_locked(account, jid)

    def _is_own_jid(self, account: str, jid: str) -> bool:
        """Whether ``jid`` is the seller's own phone (LID / PN aliases count).

        A quoted picture must inherit the sender of the *quoted* message, not
        of the reply: a customer asking "ye wala" about a picture the seller
        posted is quoting an outgoing picture, and that picture must never be
        OCR'd.  ``ContextInfo.participant`` names that sender.
        """
        jid = str(jid or "").strip()
        if not jid:
            return False
        own = str(self.get_account(account).get("jid") or "").strip()
        if not own:
            return False

        def user_part(value: str) -> str:
            return value.split("@", 1)[0].split(":", 1)[0]

        if user_part(jid) and user_part(jid) == user_part(own):
            return True
        aliases = self._alias_jids(account, own)
        return jid in aliases or own in self._alias_jids(account, jid)

    # -- messages --------------------------------------------------------
    def upsert_message(
        self,
        account: str,
        chat_jid: str,
        message_id: str,
        *,
        sender_jid: str = "",
        from_me: bool = False,
        timestamp: int = 0,
        msg_type: str = "text",
        text: str = "",
        mimetype: str = "",
        file_length: int = 0,
        proto: bytes = b"",
        quoted_for: str = "",
    ) -> None:
        account = str(account or "default")
        chat_jid = str(chat_jid or "").strip()
        message_id = str(message_id or "").strip()
        if not chat_jid or not message_id:
            return
        with self._lock:
            self._messages.execute(
                """
                INSERT INTO messages
                    (account, chat_jid, message_id, sender_jid, from_me, timestamp,
                     msg_type, text, mimetype, file_length, proto, quoted_for,
                     updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, chat_jid, message_id) DO UPDATE SET
                    sender_jid=excluded.sender_jid, from_me=excluded.from_me,
                    timestamp=excluded.timestamp, msg_type=excluded.msg_type,
                    text=excluded.text, mimetype=excluded.mimetype,
                    file_length=excluded.file_length, proto=excluded.proto,
                    quoted_for=excluded.quoted_for, updated_at=excluded.updated_at
                """,
                (
                    account, chat_jid, message_id, str(sender_jid or ""),
                    1 if from_me else 0, int(timestamp or 0), str(msg_type or "text"),
                    str(text or ""), str(mimetype or ""), int(file_length or 0),
                    sqlite3.Binary(proto or b""), str(quoted_for or ""), _now(),
                ),
            )
            self._messages.commit()

    def get_message(
        self, account: str, chat_jid: str, message_id: str
    ) -> Dict[str, Any]:
        with self._lock:
            row = self._messages.execute(
                "SELECT * FROM messages WHERE account=? AND chat_jid=? AND message_id=?",
                (str(account or "default"), str(chat_jid or ""), str(message_id or "")),
            ).fetchone()
        return dict(row) if row is not None else {}

    def get_proto(self, account: str, chat_jid: str, message_id: str) -> bytes:
        row = self.get_message(account, chat_jid, message_id)
        proto = row.get("proto") or b""
        return bytes(proto) if proto else b""

    def has_history(self, account: str) -> bool:
        """True when this account already has any locally stored chat."""
        with self._lock:
            row = self._session.execute(
                "SELECT 1 FROM chats WHERE account=? LIMIT 1",
                (str(account or "default"),),
            ).fetchone()
        return row is not None

    def count_messages(self, account: str, chat_jid: str) -> int:
        account = str(account or "default")
        chat_jid = str(chat_jid or "")
        with self._lock:
            jids = self._message_jids_locked(account, chat_jid)
            placeholders = ",".join("?" for _ in jids)
            row = self._messages.execute(
                f"SELECT COUNT(*) AS n FROM messages "
                f"WHERE account=? AND chat_jid IN ({placeholders})",
                (account, *jids),
            ).fetchone()
        return int(row["n"]) if row is not None else 0

    def _message_jids_locked(self, account: str, chat_jid: str) -> List[str]:
        """The chat JID plus every LID/phone alias it is stored under.

        WhatsApp addresses many 1:1 chats by an opaque ``@lid`` while the chat
        row / address book names the same person by ``@s.whatsapp.net`` (or the
        reverse).  The message store keys rows by the *delivery* JID, so a
        lookup on one JID alone reports "0 messages" for a chat that clearly has
        history.  Reading every alias is what makes a resolved chat's messages
        visible.  Caller holds ``self._lock``.
        """
        jids = self._alias_jids_locked(account, chat_jid) or [chat_jid]
        return list(dict.fromkeys([chat_jid, *jids]))

    def get_messages(
        self,
        account: str,
        chat_jid: str,
        limit: int = 50,
        *,
        include_from_me: bool = True,
    ) -> List[Dict[str, Any]]:
        """Recent messages, newest first, as WAHA-shaped dicts.

        ``replyTo`` is synthesised for a reply that quotes a picture, matching
        the shape :func:`whatsapp.api_client.extract_image_messages` expects.
        """
        account = str(account or "default")
        chat_jid = str(chat_jid or "")
        with self._lock:
            # A 1:1 chat can be stored under its ``@lid`` while the chat row /
            # address book names it by ``@s.whatsapp.net`` (or the reverse).
            # Read every alias so "0 messages" means "no history", never "wrong
            # JID" — the LID map is the phone's own bridge between the two.
            jids = self._message_jids_locked(account, chat_jid)
            placeholders = ",".join("?" for _ in jids)
            rows = self._messages.execute(
                f"""
                SELECT * FROM messages
                WHERE account=? AND chat_jid IN ({placeholders})
                ORDER BY timestamp DESC, rowid DESC
                LIMIT ?
                """,
                (account, *jids, max(1, int(limit or 50))),
            ).fetchall()
            quoted_rows = self._messages.execute(
                f"""
                SELECT * FROM messages
                WHERE account=? AND chat_jid IN ({placeholders}) AND quoted_for != ''
                """,
                (account, *jids),
            ).fetchall()
        records = [dict(r) for r in rows]
        quoted_by_reply: Dict[str, Dict[str, Any]] = {}
        for q in quoted_rows:
            qd = dict(q)
            reply_id = str(qd.get("quoted_for") or "")
            if reply_id and reply_id not in quoted_by_reply:
                quoted_by_reply[reply_id] = qd

        result: List[Dict[str, Any]] = []
        for rec in records:
            if not include_from_me and rec.get("from_me"):
                continue
            item = self._message_to_dict(rec)
            quoted = quoted_by_reply.get(str(rec.get("message_id") or ""))
            if quoted is not None:
                # The flag belongs to the *quoted picture*, not to the reply.
                # The shared extractor uses it to skip seller pictures quoted
                # by a customer, exactly like a standing outgoing image.
                quoted_from_me = bool(quoted.get("from_me"))
                item["replyTo"] = {
                    "id": str(quoted.get("message_id") or ""),
                    "fromMe": quoted_from_me,
                    "_data": {"key": {"fromMe": quoted_from_me}},
                    "hasMedia": True,
                    "type": "image",
                    "media": {
                        "mimetype": str(quoted.get("mimetype") or "image/jpeg"),
                        # Never fetched over HTTP: the store's proto blob is
                        # the source of truth.  The non-empty marker keeps the
                        # shared image extractor's shape check happy.
                        "url": "neonize://" + str(quoted.get("message_id") or ""),
                    },
                }
            result.append(item)
        return result

    @staticmethod
    def _message_to_dict(rec: Dict[str, Any]) -> Dict[str, Any]:
        msg_type = str(rec.get("msg_type") or "text")
        item: Dict[str, Any] = {
            "id": str(rec.get("message_id") or ""),
            "fromMe": bool(rec.get("from_me")),
            "type": msg_type,
            "timestamp": int(rec.get("timestamp") or 0),
            "hasMedia": msg_type in ("image", "video", "audio", "document", "sticker"),
            "text": str(rec.get("text") or ""),
            "body": str(rec.get("text") or ""),
            "chatId": str(rec.get("chat_jid") or ""),
        }
        if msg_type == "image":
            mime = str(rec.get("mimetype") or "image/jpeg") or "image/jpeg"
            item["mimetype"] = mime
            item["media"] = {"mimetype": mime, "url": ""}
            item["_data"] = {"type": "image", "mimetype": mime}
        elif msg_type == "video":
            item["media"] = {"mimetype": str(rec.get("mimetype") or "video/mp4"), "url": ""}
        elif msg_type == "audio":
            item["media"] = {"mimetype": str(rec.get("mimetype") or "audio/ogg"), "url": ""}
        elif msg_type == "document":
            item["media"] = {"mimetype": str(rec.get("mimetype") or "application/octet-stream"), "url": ""}
        elif msg_type == "sticker":
            item["media"] = {"mimetype": str(rec.get("mimetype") or "image/webp"), "url": ""}
        return item

    # -- matching --------------------------------------------------------
    @staticmethod
    def _chat_names(chat: Dict[str, Any]) -> List[str]:
        names: List[str] = []
        for key in ("name", "push_name", "display_name", "contact_name"):
            value = _normalize_match_text(chat.get(key))
            if value:
                names.append(value)
        jid = _normalize_match_text(chat.get("jid"))
        if jid:
            names.append(jid)
            names.append(jid.split("@")[0])
        return names

    @staticmethod
    def _contact_names(contact: Dict[str, Any]) -> List[str]:
        names: List[str] = []
        for key in ("name", "full_name", "first_name", "push_name"):
            value = _normalize_match_text(contact.get(key))
            if value:
                names.append(value)
        jid = _normalize_match_text(contact.get("jid"))
        if jid:
            names.append(jid.split("@")[0])
        return names

    def find_chat(self, account: str, target: str) -> Optional[Dict[str, Any]]:
        """Resolve an internal id to a chat dict, mirroring WAHA's ladder.

        Exact saved-name match first, then a whole-word relaxed match
        (``"12988"`` inside ``"12988 (Meesho)"``).  Groups are never
        returned.  When several candidates carry the same name, the one that
        actually holds messages wins (the seller's address book can hold a
        dead duplicate entry).
        """
        target = _normalize_match_text(target)
        if not target:
            return None
        account = str(account or "default")
        index = self._run_index.get(account)
        if index is None:
            with self._lock:
                index = self._build_chat_index_locked(account)
        return self._find_chat_in_index(index, target)

    def describe_lookup(self, account: str, target: str) -> Dict[str, Any]:
        """Evidence for one failed lookup, for the once-per-run `MISSING` hint.

        Answers counts plus a few near names so the seller can see whether the
        problem is the wrong account, an unsynced contact, or a renamed chat.
        Never raises: a diagnostic must not turn a `MISSING` chat into a crash.
        """
        target = _normalize_match_text(target)
        account = str(account or "default")
        try:
            index = self._run_index.get(account)
            if index is None:
                with self._lock:
                    index = self._build_chat_index_locked(account)
            exact_chats = index.exact.get(target, ())
            exact_contacts = index.contact_exact.get(target, ())
            near_chats = self._relaxed_positions(index.names, index.tokens, target)
            near_contacts = self._relaxed_positions(
                index.contact_names, index.contact_tokens, target
            )

            def names_at(positions, values):
                out: List[str] = []
                for position in positions:
                    for value in values[position]:
                        if value and value not in out:
                            out.append(value)
                            break
                    if len(out) >= 5:
                        break
                return out

            return {
                "chats": len(index.chats),
                "live_chats": len(index.live),
                "contacts": len(index.contacts),
                "exact_chats": len(exact_chats),
                "exact_contacts": len(exact_contacts),
                "near_chats": names_at(near_chats, index.names),
                "near_contacts": names_at(near_contacts, index.contact_names),
            }
        except Exception as exc:  # pragma: no cover - diagnostics only
            self.log.warning("neonize: lookup diagnosis failed: %s", exc)
            return {}

    # -- lookup index ----------------------------------------------------
    def prepare_chat_lookup(self, account: str) -> ChatLookupIndex:
        """Build the immutable per-run lookup snapshot.

        Called once by :class:`core.orchestrator.Orchestrator` before the scan
        workers start.  Every later :meth:`find_chat` on this account reads the
        snapshot without touching SQLite, so four workers resolve names in
        parallel instead of rebuilding the chat list for every internal id.
        """
        account = str(account or "default")
        with self._lock:
            index = self._build_chat_index_locked(account)
            self._run_index[account] = index
        return index

    def clear_chat_lookup(self, account: Optional[str] = None) -> None:
        """Drop the per-run snapshot(s) — called when a run finishes."""
        with self._lock:
            if account is None:
                self._run_index.clear()
            else:
                self._run_index.pop(str(account or "default"), None)

    def _build_chat_index_locked(self, account: str) -> ChatLookupIndex:
        """Assemble the immutable lookup snapshot (caller holds ``self._lock``)."""
        account = str(account or "default")
        # WhatsApp now addresses many one-to-one chats by an opaque LID
        # (``66645292789868@lid``) while the address book keeps the phone
        # number (``918740023243@s.whatsapp.net``).  Importing the paired
        # device's own LID map lets a saved name find the chat that really
        # holds the messages.
        self.import_lid_mappings(account)

        chats = [
            dict(chat) for chat in self.list_chats(account, include_groups=False)
        ]
        # The address book is written by the neonize event thread while four
        # scan workers read it; the caller's lock keeps this one coherent.
        contacts = [dict(row) for row in self._all_contacts_locked(account)]
        contact_by_jid = {
            str(contact.get("jid") or ""): contact for contact in contacts
        }
        aliases = self._lid_alias_map_locked(account)

        # One aggregate read instead of a ``count_messages`` call per chat.
        counts = {
            str(row["chat_jid"]): int(row["n"])
            for row in self._messages.execute(
                "SELECT chat_jid, COUNT(*) AS n FROM messages "
                "WHERE account=? GROUP BY chat_jid",
                (account,),
            ).fetchall()
        }

        names_by_chat: List[Tuple[str, ...]] = []
        live: List[int] = []
        for position, chat in enumerate(chats):
            jid = str(chat.get("jid") or "")
            chat_aliases = aliases.get(jid, (jid,))
            names = list(self._chat_names(chat))
            contact: Optional[Dict[str, Any]] = None
            for alias in chat_aliases:
                contact = contact_by_jid.get(alias)
                if contact is not None:
                    break
            if contact is not None:
                names.extend(self._contact_names(contact))
                if not chat.get("contact_jid"):
                    chat["contact_jid"] = str(contact.get("jid") or "")
                if not chat.get("contact_name"):
                    for key in ("name", "full_name", "first_name"):
                        if contact.get(key):
                            chat["contact_name"] = str(contact[key])
                            break
                if not chat.get("name"):
                    chat["name"] = str(
                        contact.get("name") or contact.get("full_name") or ""
                    )
                if not chat.get("display_name"):
                    chat["display_name"] = str(contact.get("full_name") or "")
            names_by_chat.append(
                tuple(dict.fromkeys(_normalize_match_text(name) for name in names if name))
            )
            if any(counts.get(alias, 0) > 0 for alias in chat_aliases):
                live.append(position)

        exact: Dict[str, List[int]] = {}
        tokens: Dict[str, List[int]] = {}
        for position, names in enumerate(names_by_chat):
            self._index_names(names, position, exact, tokens)

        contact_names = tuple(
            tuple(
                dict.fromkeys(
                    _normalize_match_text(name)
                    for name in self._contact_names(contact) if name
                )
            )
            for contact in contacts
        )
        contact_exact: Dict[str, List[int]] = {}
        contact_tokens: Dict[str, List[int]] = {}
        for position, names in enumerate(contact_names):
            self._index_names(names, position, contact_exact, contact_tokens)

        return ChatLookupIndex(
            account=account,
            chats=tuple(chats),
            chat_jids=frozenset(str(chat.get("jid") or "") for chat in chats),
            names=tuple(names_by_chat),
            exact={key: tuple(value) for key, value in exact.items()},
            tokens={key: tuple(value) for key, value in tokens.items()},
            live=frozenset(live),
            aliases={key: tuple(value) for key, value in aliases.items()},
            message_counts=counts,
            contacts=tuple(contacts),
            contact_names=contact_names,
            contact_exact={
                key: tuple(value) for key, value in contact_exact.items()
            },
            contact_tokens={
                key: tuple(value) for key, value in contact_tokens.items()
            },
        )

    @staticmethod
    def _index_names(
        names: Tuple[str, ...],
        position: int,
        exact: Dict[str, List[int]],
        tokens: Dict[str, List[int]],
    ) -> None:
        """Add one chat/contact position to the exact and token indexes."""
        for name in names:
            bucket = exact.get(name)
            if bucket is None:
                exact[name] = [position]
            elif bucket[-1] != position:
                bucket.append(position)
            for token in _TOKEN_RE.findall(name):
                bucket = tokens.get(token)
                if bucket is None:
                    tokens[token] = [position]
                elif bucket[-1] != position:
                    bucket.append(position)

    def _find_chat_in_index(
        self, index: ChatLookupIndex, target: str
    ) -> Optional[Dict[str, Any]]:
        """Resolve ``target`` against the snapshot — no SQLite access."""
        chosen = self._pick_live_chat(index, self._match_chats(index, target))
        if chosen is not None:
            return self._chat_dict(chosen)

        # The chat may not have been synced yet while the saved contact is
        # already known: resolve straight from the address book.
        positions = index.contact_exact.get(target)
        if not positions:
            positions = self._relaxed_positions(
                index.contact_names, index.contact_tokens, target
            )
        contact_matches = [index.contacts[position] for position in positions]
        if not contact_matches:
            return None

        # Prefer a contact that has a chat/messages — through either JID.
        def _score(contact: Dict[str, Any]) -> Tuple[int, int]:
            jid = str(contact.get("jid") or "")
            contact_aliases = index.aliases.get(jid, (jid,))
            has_chat = 1 if any(
                alias in index.chat_jids for alias in contact_aliases
            ) else 0
            messages = max(
                (index.message_counts.get(alias, 0) for alias in contact_aliases),
                default=0,
            )
            return (messages, has_chat)

        contact_matches.sort(key=_score, reverse=True)
        contact = contact_matches[0]
        jid = str(contact.get("jid") or "")
        contact_aliases = index.aliases.get(jid, (jid,))
        live = self._pick_live_chat(
            index,
            [
                chat for chat in index.chats
                if str(chat.get("jid") or "") in contact_aliases
            ],
        )
        if live is not None:
            live = dict(live)
            live["name"] = str(
                contact.get("name") or contact.get("full_name")
                or live.get("name") or ""
            )
            live["display_name"] = str(
                contact.get("full_name") or live.get("display_name") or ""
            )
            live["contact_jid"] = jid
            live["contact_name"] = str(
                contact.get("name") or contact.get("full_name") or ""
            )
            return self._chat_dict(live)
        return self._chat_dict({
            "jid": jid,
            "name": str(contact.get("name") or contact.get("full_name") or ""),
            "display_name": str(contact.get("full_name") or ""),
            "push_name": str(contact.get("push_name") or ""),
            "contact_jid": jid,
            "contact_name": str(contact.get("name") or ""),
            "is_group": 0,
            "last_message_ts": 0,
        })

    def _match_chats(
        self, index: ChatLookupIndex, target: str
    ) -> List[Dict[str, Any]]:
        """Exact matches first, then relaxed — live chats before dormant ones.

        The tiering is invisible in the result: the old code collected *every*
        exact match and let :meth:`_pick_live_chat` prefer the one holding
        messages, so searching the live subset first (and falling back to the
        full list) chooses the same chat without scanning dormant rows.
        """
        positions = index.exact.get(target, ())
        if positions:
            live = [position for position in positions if position in index.live]
            return [index.chats[position] for position in (live or positions)]

        relaxed = self._relaxed_positions(index.names, index.tokens, target)
        if not relaxed:
            return []
        live = [position for position in relaxed if position in index.live]
        return [index.chats[position] for position in (live or relaxed)]

    @staticmethod
    def _relaxed_positions(
        names: Tuple[Tuple[str, ...], ...],
        tokens: Dict[str, Tuple[int, ...]],
        target: str,
    ) -> Tuple[int, ...]:
        """Whole-word matches, via the token index when the target is a word.

        A word target (every internal id) matches exactly when it is one of
        the name's ``\\w+`` tokens — the same set ``(?<!\\w)target(?!\\w)``
        matched.  Anything else falls back to the regex over the (already
        lower-cased) names.
        """
        if _TOKEN_RE.fullmatch(target):
            return tokens.get(target, ())
        pattern = re.compile(r"(?<!\w)" + re.escape(target) + r"(?!\w)")
        return tuple(
            position for position, values in enumerate(names)
            if any(pattern.search(value) for value in values)
        )

    def _all_contacts_locked(self, account: str) -> List[sqlite3.Row]:
        # Caller holds ``self._lock``.
        return self._session.execute(
            "SELECT * FROM contacts WHERE account=?", (account,)
        ).fetchall()

    def _pick_live_chat(
        self, index: ChatLookupIndex, pool: List[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        if not pool:
            return None
        if len(pool) == 1:
            return pool[0]

        def _score(chat: Dict[str, Any]) -> Tuple[int, int, int]:
            jid = str(chat.get("jid") or "")
            return (
                int(index.message_counts.get(jid, 0)),
                1 if int(chat.get("last_message_ts") or 0) else 0,
                int(chat.get("last_message_ts") or 0),
            )

        return sorted(pool, key=_score, reverse=True)[0]

    @staticmethod
    def _chat_dict(chat: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(chat.get("jid") or ""),
            "chatId": str(chat.get("jid") or ""),
            "remoteJid": str(chat.get("jid") or ""),
            "name": str(chat.get("name") or chat.get("contact_name") or ""),
            "pushName": str(chat.get("push_name") or ""),
            "displayName": str(chat.get("display_name") or ""),
            "subject": str(chat.get("display_name") or ""),
            "verifiedName": str(chat.get("contact_name") or ""),
            "isGroup": bool(int(chat.get("is_group") or 0)),
            "lastMessageTimestamp": int(chat.get("last_message_ts") or 0),
        }

    # -- history ingestion ----------------------------------------------
    def ingest_history_sync(self, account: str, data: Any) -> Tuple[int, int]:
        """Store one ``HistorySyncEv.Data`` payload.

        Returns ``(chats, messages)`` counts written.  Safe to call repeatedly:
        every row is an upsert keyed by its immutable id.
        """
        account = str(account or "default")
        chats = 0
        messages = 0
        # The initial history payload also carries the phone's LID <-> phone
        # number table; keep it even when the paired-device DB is unavailable.
        try:
            lid_mappings = list(
                getattr(data, "phoneNumberToLidMappings", []) or []
            )
        except Exception:
            lid_mappings = []
        lid_pairs = [
            (
                str(getattr(mapping, "lidJID", "") or "").strip(),
                str(getattr(mapping, "pnJID", "") or "").strip(),
            )
            for mapping in lid_mappings
        ]
        # These two fields are plain strings, not neonize JID messages.
        if lid_pairs:
            self.upsert_lid_mappings(account, lid_pairs)
        try:
            conversations = list(data.conversations or [])
        except Exception:
            conversations = []
        for conv in conversations:
            try:
                jid = str(conv.ID or "").strip()
            except Exception:
                jid = ""
            if not jid:
                continue
            name = str(getattr(conv, "name", "") or "").strip()
            display_name = str(getattr(conv, "displayName", "") or "").strip()
            last_ts = 0
            try:
                last_ts = int(getattr(conv, "lastMsgTimestamp", 0) or 0)
            except Exception:
                last_ts = 0
            self.upsert_chat(
                account, jid, name=name, display_name=display_name,
                last_message_ts=last_ts,
            )
            chats += 1
            try:
                conv_messages = list(conv.messages or [])
            except Exception:
                conv_messages = []
            for history_msg in conv_messages:
                # ``Conversation.messages`` holds ``HistorySyncMsg`` wrappers
                # (``message`` + ``msgOrderID``), not bare WebMessageInfo.
                web_msg = getattr(history_msg, "message", None)
                if web_msg is None:
                    continue
                if self._store_web_message(account, jid, web_msg):
                    messages += 1
        # Pushnames travel with the sync too.
        try:
            pushnames = list(data.pushnames or [])
        except Exception:
            pushnames = []
        for push in pushnames:
            try:
                jid = _jid_string(getattr(push, "ID", None))
                nickname = str(getattr(push, "pushname", "") or "").strip()
            except Exception:
                continue
            if jid and nickname:
                # The address book is the only source of names: enrich an
                # already-saved contact, never create a row for an unsaved
                # chat partner (that is how groups/broadcasts used to leak
                # back into the store after a sync).
                self._set_contact_pushname(account, jid, nickname)
        return chats, messages

    def ingest_message_event(self, account: str, event: Any) -> bool:
        """Store one live ``MessageEv``.  Returns True when a row was written."""
        account = str(account or "default")
        info = getattr(event, "Info", None)
        message = getattr(event, "Message", None)
        source = getattr(info, "MessageSource", None) if info is not None else None
        chat_jid = _jid_string(getattr(source, "Chat", None)) if source is not None else ""
        if not chat_jid:
            return False
        message_id = str(getattr(info, "ID", "") or "") if info is not None else ""
        if not message_id:
            return False
        sender = _jid_string(getattr(source, "Sender", None)) if source is not None else ""
        from_me = bool(getattr(source, "IsFromMe", False)) if source is not None else False
        try:
            timestamp = int(getattr(info, "Timestamp", 0) or 0) if info is not None else 0
        except Exception:
            timestamp = 0
        push_name = str(getattr(info, "Pushname", "") or "") if info is not None else ""

        desc = describe_e2e_message(message)
        self.upsert_chat(
            account, chat_jid, push_name=push_name,
            last_message_ts=timestamp,
        )
        self.upsert_message(
            account, chat_jid, message_id,
            sender_jid=sender, from_me=from_me, timestamp=timestamp,
            msg_type=desc["msg_type"], text=desc["text"],
            mimetype=desc["mimetype"], file_length=desc["file_length"],
            proto=desc["proto"],
        )
        self._ingest_quoted(account, chat_jid, message, message_id, timestamp, from_me, sender)
        return True

    def _store_web_message(self, account: str, chat_jid: str, web_msg: Any) -> bool:
        key = getattr(web_msg, "key", None)
        remote = _jid_string(getattr(key, "remoteJID", None)) if key is not None else ""
        if remote and remote != chat_jid:
            # Trust the message's own chat when the container differs.
            chat_jid = remote
        message_id = str(getattr(key, "ID", "") or "") if key is not None else ""
        if not message_id:
            return False
        from_me = bool(getattr(key, "fromMe", False)) if key is not None else False
        try:
            timestamp = int(getattr(web_msg, "messageTimestamp", 0) or 0)
        except Exception:
            timestamp = 0
        push_name = str(getattr(web_msg, "pushName", "") or "")
        participant = _jid_string(getattr(web_msg, "participant", None))
        desc = describe_e2e_message(getattr(web_msg, "message", None))
        if remote:
            self.upsert_chat(account, remote, push_name=push_name, last_message_ts=timestamp)
        self.upsert_message(
            account, chat_jid, message_id,
            sender_jid=participant, from_me=from_me, timestamp=timestamp,
            msg_type=desc["msg_type"], text=desc["text"],
            mimetype=desc["mimetype"], file_length=desc["file_length"],
            proto=desc["proto"],
        )
        self._ingest_quoted(
            account, chat_jid, getattr(web_msg, "message", None),
            message_id, timestamp, from_me, participant,
        )
        return True

    def _ingest_quoted(
        self,
        account: str,
        chat_jid: str,
        message: Any,
        reply_message_id: str,
        timestamp: int,
        from_me: bool,
        sender_jid: str,
    ) -> None:
        """Store a picture a reply quotes, so it can be OCR'd too.

        The quoted picture keeps the sender of the **quoted** message, not of
        the reply.  ``ContextInfo.participant`` identifies that sender: a
        customer asking "ye wala" about a picture the seller posted is quoting
        an outgoing picture, and that picture must never be scanned.  The
        reply's flag is only a fallback when the quote carries no participant
        and the picture is not already in the store.
        """
        if message is None or not reply_message_id:
            return
        try:
            context = _message_context(message)
            quoted = getattr(context, "quotedMessage", None) if context is not None else None
        except Exception:
            quoted = None
        if quoted is None:
            return
        desc = describe_e2e_message(quoted)
        if desc["msg_type"] != "image":
            return
        stanza_id = ""
        try:
            stanza_id = str(getattr(context, "stanzaID", "") or "")
        except Exception:
            stanza_id = ""
        if not stanza_id:
            return
        participant = ""
        try:
            if context is not None:
                participant = _jid_string(getattr(context, "participant", None))
        except Exception:  # pragma: no cover - defensive protobuf access
            participant = ""
        own_jid = str(self.get_account(account).get("jid") or "").strip()
        if participant and own_jid:
            quoted_from_me = self._is_own_jid(account, participant)
        else:
            # The quote itself has no sender field: reuse the stored row when
            # the picture is already in the chat, otherwise keep the old
            # reply-flag fallback rather than inventing a sender.
            row = None
            try:
                row = self._messages.execute(
                    "SELECT from_me FROM messages WHERE account=? AND chat_jid=? "
                    "AND message_id=?",
                    (account, chat_jid, stanza_id),
                ).fetchone()
            except Exception:  # pragma: no cover - defensive db access
                row = None
            quoted_from_me = bool(row["from_me"]) if row is not None else bool(from_me)
        self.upsert_message(
            account, chat_jid, stanza_id,
            sender_jid=participant or sender_jid, from_me=quoted_from_me,
            timestamp=timestamp,
            msg_type="image", mimetype=desc["mimetype"] or "image/jpeg",
            file_length=desc["file_length"], proto=desc["proto"],
            quoted_for=reply_message_id,
        )
