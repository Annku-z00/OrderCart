"""Small SQLite store for per-chat auto-reply state.

Lives in ``state/auto_reply.db`` — deliberately separate from the extraction
state (``state/state.db``) so an auto-reply decision can never mark an order as
processed, and vice versa.  A reprocess or a deleted order row never changes
whether the bot already greeted a customer.

Schema is created on open; a missing or unreadable file is not fatal.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Dict, Optional


class AutoReplyStore:
    def __init__(self, path: str, logger: Any = None):
        self.path = os.path.abspath(str(path or "state/auto_reply.db"))
        self.log = logger
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        try:
            with self._connect() as con:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS chats ("
                    "account TEXT NOT NULL, chat_jid TEXT NOT NULL, "
                    "last_action TEXT NOT NULL DEFAULT '', "
                    "last_reply_at REAL NOT NULL DEFAULT 0, "
                    "reply_count INTEGER NOT NULL DEFAULT 0, "
                    "order_id TEXT NOT NULL DEFAULT '', "
                    "has_frame INTEGER NOT NULL DEFAULT 0, "
                    "pending_confirm INTEGER NOT NULL DEFAULT 0, "
                    "created_at REAL NOT NULL, updated_at REAL NOT NULL, "
                    "PRIMARY KEY (account, chat_jid))"
                )
                columns = {
                    str(row["name"])
                    for row in con.execute("PRAGMA table_info(chats)")
                }
                if "has_frame" not in columns:
                    con.execute(
                        "ALTER TABLE chats ADD COLUMN has_frame "
                        "INTEGER NOT NULL DEFAULT 0"
                    )
                if "pending_confirm" not in columns:
                    con.execute(
                        "ALTER TABLE chats ADD COLUMN pending_confirm "
                        "INTEGER NOT NULL DEFAULT 0"
                    )
                if "confirm_claimed" not in columns:
                    con.execute(
                        "ALTER TABLE chats ADD COLUMN confirm_claimed "
                        "INTEGER NOT NULL DEFAULT 0"
                    )
                if "order_ids" not in columns:
                    con.execute(
                        "ALTER TABLE chats ADD COLUMN order_ids "
                        "TEXT NOT NULL DEFAULT ''"
                    )
                if "confirm_claimed_at" not in columns:
                    con.execute(
                        "ALTER TABLE chats ADD COLUMN confirm_claimed_at "
                        "REAL NOT NULL DEFAULT 0"
                    )
        except sqlite3.Error as exc:  # pragma: no cover - disk failure
            self._warn("could not open %s: %s", self.path, exc)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=2.0)
        con.row_factory = sqlite3.Row
        return con

    def _warn(self, message: str, *args: Any) -> None:
        if self.log is not None:
            try:
                self.log.warning(message, *args)
            except Exception:
                pass

    def get(self, account: str, chat_jid: str) -> Dict[str, Any]:
        with self._lock:
            try:
                with self._connect() as con:
                    row = con.execute(
                        "SELECT * FROM chats WHERE account=? AND chat_jid=?",
                        (str(account), str(chat_jid)),
                    ).fetchone()
                return dict(row) if row is not None else {}
            except sqlite3.Error as exc:  # pragma: no cover
                self._warn("auto reply store read failed: %s", exc)
                return {}

    def record_reply(
        self, account: str, chat_jid: str, action: str,
        order_id: str = "",
    ) -> None:
        """Bump the reply counter and stamp the last reply time."""
        now = time.time()
        with self._lock:
            try:
                with self._connect() as con:
                    con.execute(
                        "INSERT INTO chats (account, chat_jid, last_action, "
                        "last_reply_at, reply_count, order_id, created_at, updated_at) "
                        "VALUES (?,?,?,?,1,?,?,?) "
                        "ON CONFLICT(account, chat_jid) DO UPDATE SET "
                        "last_action=excluded.last_action, "
                        "last_reply_at=excluded.last_reply_at, "
                        "reply_count=chats.reply_count+1, "
                        "order_id=CASE WHEN excluded.order_id != '' "
                        "THEN excluded.order_id ELSE chats.order_id END, "
                        "pending_confirm=CASE WHEN excluded.last_action='confirm' "
                        "THEN 0 ELSE chats.pending_confirm END, "
                        "confirm_claimed=CASE WHEN excluded.last_action='confirm' "
                        "THEN 0 ELSE chats.confirm_claimed END, "
                        "confirm_claimed_at=CASE WHEN excluded.last_action='confirm' "
                        "THEN 0 ELSE chats.confirm_claimed_at END, "
                        "has_frame=CASE WHEN excluded.last_action='confirm' "
                        "THEN 0 ELSE chats.has_frame END, "
                        "order_ids=CASE WHEN excluded.order_id != '' "
                        "THEN CASE WHEN ',' || chats.order_ids || ',' LIKE "
                        "'%,' || excluded.order_id || ',%' "
                        "THEN chats.order_ids "
                        "ELSE CASE WHEN chats.order_ids = '' "
                        "THEN excluded.order_id "
                        "ELSE chats.order_ids || ',' || excluded.order_id END END "
                        "ELSE chats.order_ids END, "
                        "updated_at=excluded.updated_at",
                        (str(account), str(chat_jid), str(action), now,
                         str(order_id or ""), now, now),
                    )
            except sqlite3.Error as exc:  # pragma: no cover
                self._warn("auto reply store write failed: %s", exc)

    def mark_order_seen(self, account: str, chat_jid: str, order_id: str) -> None:
        """Remember an id and hold the confirmation until the frame photo.

        ``pending_confirm`` is what keeps the bot quiet in that window: the id
        is on file, so asking for it again would be noise.
        """
        now = time.time()
        with self._lock:
            try:
                with self._connect() as con:
                    con.execute(
                        "INSERT INTO chats (account, chat_jid, last_action, "
                        "order_id, has_frame, pending_confirm, created_at, updated_at) "
                        "VALUES (?,?,?,?,0,1,?,?) "
                        "ON CONFLICT(account, chat_jid) DO UPDATE SET "
                        "order_id=excluded.order_id, pending_confirm=1, "
                        "last_action='order_seen', "
                        "updated_at=excluded.updated_at",
                        (str(account), str(chat_jid), "order_seen", str(order_id),
                         now, now),
                    )
            except sqlite3.Error as exc:  # pragma: no cover
                self._warn("auto reply store write failed: %s", exc)

    def mark_frame(self, account: str, chat_jid: str) -> None:
        """Remember that the customer already sent the product / frame photo.

        A confirmation needs that photo, so the flag is what lets a later order
        screenshot confirm straight away.  It is cleared again after each
        confirmation, so the next order needs its own photo.
        """
        now = time.time()
        with self._lock:
            try:
                with self._connect() as con:
                    con.execute(
                        "INSERT INTO chats (account, chat_jid, last_action, "
                        "order_id, has_frame, pending_confirm, created_at, updated_at) "
                        "VALUES (?,?,?,?,1,0,?,?) "
                        "ON CONFLICT(account, chat_jid) DO UPDATE SET "
                        "has_frame=1, updated_at=excluded.updated_at",
                        (str(account), str(chat_jid), "frame_seen", "", now, now),
                    )
            except sqlite3.Error as exc:  # pragma: no cover
                self._warn("auto reply store write failed: %s", exc)

    def claim_confirmation(
        self, account: str, chat_jid: str, order_id: str,
        stale_after: float = 90.0,
    ) -> bool:
        """Reserve this chat's single confirmation.  True for the first caller.

        A chat whose id screenshot and frame photos arrive as a burst decides
        CONFIRM once per message, because the reply itself is delayed 4-20 s
        and the stored ``last_action`` only changes *after* the send.  Without
        this claim four photos would send four confirmations.  The claim is
        written at **decision** time, so the second photo sees the first one's
        reservation and stays silent.  ``record_reply`` clears it once the
        confirmation has actually gone out.

        **Restart safety:** a claim is stamped with the time it was taken.  A
        confirmation whose send died with the app would otherwise hold the
        claim forever and the customer would never be confirmed.  A claim
        older than ``stale_after`` seconds (the send delay tops out near 30 s,
        so this is generous) is treated as dead and reclaimed by the next
        caller.
        """
        key = str(order_id or "").strip()
        if not key:
            return False
        stale = max(1.0, float(stale_after))
        with self._lock:
            try:
                with self._connect() as con:
                    # The claim is written atomically: ``WHERE confirm_claimed
                    # = 0`` makes rowcount 1 exactly for the caller that won
                    # the 0 -> 1 flip, and 0 for every later one.  A claim that
                    # is stale (its process died before the send) is reclaimed
                    # in the same statement, so a burst cannot steal it twice.
                    # The row is created first so the conditional UPDATE has
                    # something to update.
                    now = time.time()
                    con.execute(
                        "INSERT OR IGNORE INTO chats (account, chat_jid, "
                        "created_at, updated_at) VALUES (?,?,?,?)",
                        (str(account), str(chat_jid), now, now),
                    )
                    cursor = con.execute(
                        "UPDATE chats SET confirm_claimed=1, "
                        "confirm_claimed_at=?, order_id=?, "
                        "last_action='confirm_pending', updated_at=? "
                        "WHERE account=? AND chat_jid=? "
                        "AND (confirm_claimed=0 "
                        "OR updated_at < ?)",
                        (now, key, now, str(account), str(chat_jid),
                         now - stale),
                    )
                    won = cursor.rowcount == 1
            except sqlite3.Error as exc:  # pragma: no cover
                self._warn("auto reply claim write failed: %s", exc)
                return False
            return won

    def remember_order_ids(self, account: str, chat_jid: str, order_ids: Any) -> None:
        """Store the distinct order ids this chat's screenshots carried."""
        keys = [str(v or "").strip() for v in (order_ids or [])]
        keys = [v for v in dict.fromkeys(keys) if v]
        if not keys:
            return
        with self._lock:
            try:
                with self._connect() as con:
                    con.execute(
                        "INSERT INTO chats (account, chat_jid, order_ids, "
                        "created_at, updated_at) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(account, chat_jid) DO UPDATE SET "
                        "order_ids=excluded.order_ids, "
                        "updated_at=excluded.updated_at",
                        (str(account), str(chat_jid), ",".join(keys),
                         time.time(), time.time()),
                    )
            except sqlite3.Error as exc:  # pragma: no cover
                self._warn("auto reply order_ids write failed: %s", exc)

    def clear(self, account: str, chat_jid: Optional[str] = None) -> int:
        """Forget one chat (or every chat of an account).  Returns row count."""
        with self._lock:
            try:
                with self._connect() as con:
                    cursor = (
                        con.execute("DELETE FROM chats WHERE account=? AND chat_jid=?",
                                    (str(account), str(chat_jid)))
                        if chat_jid else
                        con.execute("DELETE FROM chats WHERE account=?", (str(account),))
                    )
                    return cursor.rowcount
            except sqlite3.Error as exc:  # pragma: no cover
                self._warn("auto reply store delete failed: %s", exc)
                return 0
