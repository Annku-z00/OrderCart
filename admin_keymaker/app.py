"""
admin_keymaker/app.py
=====================

KeyMaker - the seller's window: one row per customer, one button per decision.

Layout
------
* **header** - the mark, the public key id, the repository the *Publish*
  button writes to;
* **left** - search + the client grid (customer, key hint, PC, expiry, days
  left, status).  Colours follow the status: green active, amber expiring,
  red revoked / expired;
* **right** - the selected licence: customer, PC ID, expiry (with +30 d /
  +90 d / +1 y / lifetime), notes, and the actions *Copy key*, *Save*,
  *Revoke* / *Restore*, *Rebind to this PC ID*, *Delete*;
* **footer** - the last action, in words ("Published 12 rows", "Revoked …").

Rules
-----
* Every change is written to ``clients.json`` at once, but **nothing reaches a
  customer until Publish** - the app is offline-first on purpose, so the seller
  can prepare a batch and publish once.
* Publish signs, *verifies its own signature*, then commits through the GitHub
  contents API.  An invalid list is never published.
* Deleting asks twice (the row disappears from the signed list, so the
  customer's next check refuses the key).

Dark palette: the same values as ``ui/style.css`` / ``client_guard/ui.py``.
"""

from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional

from msguard import keyfmt, ledger
from msguard.hwid import normalize_pc_id

from .store import AdminError, AdminStore

COLORS = {
    "page": "#08090B",
    "shell": "#0E1013",
    "rail": "#14161A",
    "card": "#191C22",
    "card2": "#20242C",
    "input": "#1B1E24",
    "ink": "#E7EAF0",
    "ink2": "#BDC4CE",
    "muted": "#8A92A0",
    "hair": "#2A2F38",
    "blue": "#3B82F6",
    "blue_hi": "#2F6FD8",
    "ok": "#3FB950",
    "warn": "#D29922",
    "bad": "#F85149",
}

FONT = "Segoe UI"
MONO = "Consolas"

#: Where KeyMaker keeps ``clients.json`` / ``private.pem`` / ``git.json``.
DEFAULT_FOLDER = os.path.dirname(os.path.abspath(__file__))


def default_folder() -> str:
    """The folder KeyMaker reads its files from.

    Frozen (``AdminKeyMaker.exe``) the answer is the folder beside the exe, not
    ``_internal`` - the seller's ``private.pem`` and ``clients.json`` must stay
    easy to back up and find, and must never end up inside the bundle.
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return DEFAULT_FOLDER


def _short_pc(pc_id: Any, keep: int = 10) -> str:
    digits = normalize_pc_id(pc_id or "")
    return ("…" + digits[-keep:]) if len(digits) > keep else digits


def _status_tone(row: Dict[str, Any]) -> str:
    """``ok`` / ``warn`` / ``bad`` for the grid and the status pill."""
    if str(row.get("status") or "") == ledger.STATUS_REVOKED:
        return "bad"
    if ledger.is_lifetime(row.get("expiry")):
        return "ok"
    left = ledger.days_left(row.get("expiry"))
    if left is None:
        return "muted"
    if left < 0:
        return "bad"
    return "warn" if left <= 14 else "ok"


def _days_text(row: Dict[str, Any]) -> str:
    if ledger.is_lifetime(row.get("expiry")):
        return "never"
    left = ledger.days_left(row.get("expiry"))
    if left is None:
        return "-"
    if left < 0:
        return f"{-left} d ago"
    return f"{left} d"


class KeyMakerApp:
    """The whole window; :meth:`run` starts the main loop."""

    def __init__(self, root: Optional[Any] = None, folder: str = "") -> None:
        self.store = AdminStore(folder or default_folder())
        self.rows: List[Dict[str, Any]] = []
        self.selected: Optional[Dict[str, Any]] = None
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self.root = root or tk.Tk()
        self.root.title("KeyMaker - Meesho Guard licences")
        self.root.configure(bg=COLORS["page"])
        self.root.geometry("1140x700")
        self.root.minsize(1000, 620)
        self._style()
        self._build()
        self.refresh()
        self._pump()

    # ------------------------------------------------------------------
    # chrome
    # ------------------------------------------------------------------
    def _style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "KM.Treeview",
            background=COLORS["rail"],
            fieldbackground=COLORS["rail"],
            foreground=COLORS["ink"],
            rowheight=26,
            borderwidth=0,
        )
        style.configure(
            "KM.Treeview.Heading",
            background=COLORS["card2"],
            foreground=COLORS["muted"],
            relief="flat",
            font=(FONT, 9, "bold"),
        )
        style.map(
            "KM.Treeview",
            background=[("selected", COLORS["card2"])],
            foreground=[("selected", COLORS["ink"])],
        )
        style.map("KM.Treeview.Heading", background=[("active", COLORS["input"])])

    def _label(self, parent: Any, text: str = "", **kw: Any) -> Any:
        kw.setdefault("bg", COLORS["card"])
        kw.setdefault("fg", COLORS["ink2"])
        kw.setdefault("font", (FONT, 10))
        kw.setdefault("anchor", "w")
        return tk.Label(parent, text=text, **kw)

    def _entry(self, parent: Any, variable: Any, **kw: Any) -> Any:
        kw.setdefault("bg", COLORS["input"])
        kw.setdefault("fg", COLORS["ink"])
        kw.setdefault("font", (FONT, 10))
        return tk.Entry(
            parent,
            textvariable=variable,
            insertbackground=COLORS["ink"],
            relief="flat",
            **kw,
        )

    def _button(self, parent: Any, text: str, command: Any, kind: str = "ghost") -> Any:
        palette = {
            "primary": (COLORS["blue"], "#FFFFFF", COLORS["blue_hi"]),
            "danger": (COLORS["bad"], "#FFFFFF", "#D63A32"),
            "ghost": (COLORS["card2"], COLORS["ink2"], COLORS["input"]),
        }
        bg, fg, active = palette.get(kind, palette["ghost"])
        return tk.Button(
            parent,
            text=text,
            command=command,
            relief="flat",
            bd=0,
            bg=bg,
            fg=fg,
            activebackground=active,
            activeforeground=fg,
            cursor="hand2",
            font=(FONT, 9, "bold" if kind != "ghost" else "normal"),
            padx=12,
            pady=6,
            highlightthickness=0,
        )

    # ------------------------------------------------------------------
    # layout
    # ------------------------------------------------------------------
    def _build(self) -> None:
        header = tk.Frame(self.root, bg=COLORS["shell"])
        header.pack(fill="x")
        inner = tk.Frame(header, bg=COLORS["shell"])
        inner.pack(fill="x", padx=18, pady=12)

        titles = tk.Frame(inner, bg=COLORS["shell"])
        titles.pack(side="left")
        tk.Label(
            titles, text="KeyMaker", bg=COLORS["shell"], fg=COLORS["ink"],
            font=(FONT, 16, "bold"),
        ).pack(anchor="w")
        self.subtitle = tk.Label(
            titles, text="", bg=COLORS["shell"], fg=COLORS["muted"], font=(FONT, 9),
        )
        self.subtitle.pack(anchor="w")

        actions = tk.Frame(inner, bg=COLORS["shell"])
        actions.pack(side="right")
        self._button(actions, "Git settings", self._git_settings).pack(side="left", padx=(0, 8))
        self._button(actions, "Export list", self._export).pack(side="left", padx=(0, 8))
        self._button(actions, "Publish", self._publish, kind="primary").pack(side="left")

        body = tk.Frame(self.root, bg=COLORS["page"])
        body.pack(fill="both", expand=True, padx=14, pady=12)

        left = tk.Frame(body, bg=COLORS["card"], highlightthickness=1,
                        highlightbackground=COLORS["hair"])
        left.pack(side="left", fill="both", expand=True)
        self._build_grid(left)
        right = tk.Frame(body, bg=COLORS["card"], width=380, highlightthickness=1,
                         highlightbackground=COLORS["hair"])
        right.pack(side="left", fill="y", padx=(12, 0))
        right.pack_propagate(False)
        self._build_details(right)

        self.status = tk.Label(
            self.root, text="Ready.", bg=COLORS["page"], fg=COLORS["muted"],
            font=(FONT, 9), anchor="w",
        )
        self.status.pack(fill="x", padx=18, pady=(0, 10))

    def _build_grid(self, parent: Any) -> None:
        bar = tk.Frame(parent, bg=COLORS["card"])
        bar.pack(fill="x", padx=14, pady=(12, 8))
        self.search_var = tk.StringVar()
        search = self._entry(bar, self.search_var)
        search.pack(side="left", fill="x", expand=True, ipady=6)
        search.bind("<KeyRelease>", lambda _e: self.refresh())
        self._button(bar, "Clear", lambda: (self.search_var.set(""), self.refresh())).pack(
            side="left", padx=(8, 0)
        )
        self._button(bar, "New client", self._new_client, kind="primary").pack(
            side="left", padx=(8, 0)
        )

        holder = tk.Frame(parent, bg=COLORS["card"])
        holder.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        columns = ("customer", "key", "pc", "expiry", "days", "status")
        self.tree = ttk.Treeview(
            holder, columns=columns, show="headings", style="KM.Treeview",
            selectmode="browse",
        )
        for name, title, width, anchor in (
            ("customer", "CUSTOMER", 190, "w"),
            ("key", "KEY", 150, "w"),
            ("pc", "PC", 120, "w"),
            ("expiry", "EXPIRES", 100, "w"),
            ("days", "LEFT", 80, "w"),
            ("status", "STATUS", 90, "w"),
        ):
            self.tree.heading(name, text=title)
            self.tree.column(name, width=width, anchor=anchor, stretch=name == "customer")
        for tone, colour in (("ok", COLORS["ok"]), ("warn", COLORS["warn"]),
                             ("bad", COLORS["bad"]), ("muted", COLORS["muted"])):
            self.tree.tag_configure(tone, foreground=colour)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(holder, orient="vertical", command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._on_select())
        self.tree.bind("<Double-1>", lambda _e: self._copy_key())

    def _build_details(self, parent: Any) -> None:
        pad = tk.Frame(parent, bg=COLORS["card"])
        pad.pack(fill="both", expand=True, padx=16, pady=14)

        self._label(pad, "LICENCE", fg=COLORS["muted"], font=(FONT, 8, "bold")).pack(fill="x")
        self.detail_state = self._label(pad, "Select a licence on the left.",
                                       fg=COLORS["muted"], font=(FONT, 9))
        self.detail_state.pack(fill="x", pady=(2, 10))

        self._label(pad, "Customer", fg=COLORS["muted"], font=(FONT, 8)).pack(fill="x")
        self.customer_var = tk.StringVar()
        self._entry(pad, self.customer_var).pack(fill="x", ipady=5, pady=(2, 8))

        self._label(pad, "Licence key", fg=COLORS["muted"], font=(FONT, 8)).pack(fill="x")
        self.key_var = tk.StringVar()
        self._entry(pad, self.key_var, state="readonly", readonlybackground=COLORS["input"],
                    font=(MONO, 10)).pack(fill="x", ipady=5, pady=(2, 8))

        self._label(pad, "PC ID (64 hex)", fg=COLORS["muted"], font=(FONT, 8)).pack(fill="x")
        self.pc_var = tk.StringVar()
        self._entry(pad, self.pc_var, font=(MONO, 9)).pack(fill="x", ipady=5, pady=(2, 8))

        self._label(pad, "Expiry (YYYY-MM-DD or lifetime)", fg=COLORS["muted"],
                    font=(FONT, 8)).pack(fill="x")
        self.expiry_var = tk.StringVar()
        self._entry(pad, self.expiry_var).pack(fill="x", ipady=5, pady=(2, 6))

        quick = tk.Frame(pad, bg=COLORS["card"])
        quick.pack(fill="x", pady=(0, 10))
        for text, days in (("+30 d", 30), ("+90 d", 90), ("+1 y", 365), ("Lifetime", 0)):
            self._button(
                quick, text, (lambda d=days: self._extend(d))
            ).pack(side="left", padx=(0, 6))

        self._label(pad, "Notes", fg=COLORS["muted"], font=(FONT, 8)).pack(fill="x")
        self.notes_var = tk.StringVar()
        self._entry(pad, self.notes_var).pack(fill="x", ipady=5, pady=(2, 12))

        row = tk.Frame(pad, bg=COLORS["card"])
        row.pack(fill="x", pady=(0, 6))
        self._button(row, "Save", self._save, kind="primary").pack(side="left")
        self._button(row, "Copy key", self._copy_key).pack(side="left", padx=(6, 0))
        self._button(row, "Rebind", self._rebind).pack(side="left", padx=(6, 0))

        row2 = tk.Frame(pad, bg=COLORS["card"])
        row2.pack(fill="x")
        self.status_btn = self._button(row2, "Revoke", self._toggle_status, kind="danger")
        self.status_btn.pack(side="left")
        self._button(row2, "Delete", self._delete, kind="danger").pack(side="left", padx=(6, 0))

        self.hint = self._label(
            pad,
            "",
            fg=COLORS["muted"], font=(FONT, 8), justify="left", wraplength=330,
        )
        self.hint.pack(fill="x", side="bottom")

    # ------------------------------------------------------------------
    # data
    # ------------------------------------------------------------------
    def refresh(self, select_key: str = "") -> None:
        """Reload ``clients.json`` into the grid (optionally re-selecting a key)."""
        try:
            self.rows = self.store.find(self.search_var.get())
        except AdminError as exc:
            self._say(str(exc), "bad")
            return
        keep = select_key or (self.selected or {}).get("key", "")
        self.tree.delete(*self.tree.get_children())
        chosen = ""
        for row in self.rows:
            tone = _status_tone(row)
            iid = AdminStore.hash_of(row)
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    row.get("customer"),
                    "…" + keyfmt.key_hint(row.get("key") or "").lstrip("."),
                    _short_pc(row.get("pc_id")) or "(not bound)",
                    row.get("expiry"),
                    _days_text(row),
                    row.get("status"),
                ),
                tags=(tone,),
            )
            if keep and iid == AdminStore.hash_of({"key": keep}):
                chosen = iid
        if chosen:
            self.tree.selection_set(chosen)
            self.tree.see(chosen)
        total = len(self.store.clients)
        active = sum(1 for r in self.store.clients if _status_tone(r) == "ok")
        key_id = self.store.key_id
        self.subtitle.configure(
            text=(
                f"{total} licence{'s' if total != 1 else ''} · {active} active · "
                + (f"signing key {key_id}" if key_id else "NO SIGNING KEY - run tools\\generate_msguard_keys.py")
            )
        )
        self._on_select()

    def _row_for(self, iid: str) -> Optional[Dict[str, Any]]:
        for row in self.rows:
            if AdminStore.hash_of(row) == iid:
                return row
        return None

    def _on_select(self) -> None:
        selection = self.tree.selection()
        row = self._row_for(selection[0]) if selection else None
        self.selected = row
        if row is None:
            self.detail_state.configure(text="Select a licence on the left.", fg=COLORS["muted"])
            for var in (self.customer_var, self.key_var, self.pc_var,
                        self.expiry_var, self.notes_var):
                var.set("")
            self.hint.configure(text="")
            return
        tone = _status_tone(row)
        left = "never expires" if ledger.is_lifetime(row.get("expiry")) else (
            f"{_days_text(row)} left"
        )
        self.detail_state.configure(
            text=f"{row.get('status')} · {left}", fg=COLORS[tone]
        )
        self.customer_var.set(str(row.get("customer") or ""))
        self.key_var.set(str(row.get("key") or ""))
        self.pc_var.set(str(row.get("pc_id") or ""))
        self.expiry_var.set(str(row.get("expiry") or ""))
        self.notes_var.set(str(row.get("notes") or ""))
        self.status_btn.configure(
            text="Restore" if row.get("status") == ledger.STATUS_REVOKED else "Revoke"
        )
        self.hint.configure(
            text=(
                "Send the customer this key. It only unlocks the PC whose ID is "
                "shown above; Publish to make a change reach them."
            )
        )

    def _say(self, message: str, tone: str = "muted") -> None:
        self.status.configure(text=str(message), fg=COLORS.get(tone, COLORS["muted"]))

    # ------------------------------------------------------------------
    # actions
    # ------------------------------------------------------------------
    def _new_client(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("New client")
        dialog.configure(bg=COLORS["page"])
        dialog.geometry("440x300")
        dialog.transient(self.root)
        pad = tk.Frame(dialog, bg=COLORS["card"])
        pad.pack(fill="both", expand=True, padx=12, pady=12)
        fields: Dict[str, Any] = {}
        for name, label, default in (
            ("customer", "Customer name", ""),
            ("pc_id", "PC ID (leave empty until they send it)", ""),
            ("expiry", "Expiry (YYYY-MM-DD, or blank for +1 year)", ""),
            ("notes", "Notes", ""),
        ):
            self._label(pad, label, fg=COLORS["muted"], font=(FONT, 8)).pack(fill="x")
            var = tk.StringVar(value=default)
            self._entry(pad, var).pack(fill="x", ipady=5, pady=(2, 8))
            fields[name] = var

        def commit() -> None:
            try:
                row = self.store.add(
                    fields["customer"].get(),
                    fields["pc_id"].get(),
                    expiry=fields["expiry"].get(),
                    notes=fields["notes"].get(),
                )
            except AdminError as exc:
                self._say(str(exc), "bad")
                return
            dialog.destroy()
            self.search_var.set("")
            self.refresh(select_key=row["key"])
            self._say(f"Issued {row['key']} for {row['customer']} - press Publish to deliver it.", "ok")

        bar = tk.Frame(pad, bg=COLORS["card"])
        bar.pack(fill="x", side="bottom")
        self._button(bar, "Create key", commit, kind="primary").pack(side="right")
        self._button(bar, "Cancel", dialog.destroy).pack(side="right", padx=(0, 8))
        dialog.bind("<Return>", lambda _e: commit())
        dialog.grab_set()

    def _save(self) -> None:
        if not self.selected:
            self._say("Select a licence first.", "warn")
            return
        try:
            row = self.store.update(
                self.selected["key"],
                customer=self.customer_var.get(),
                pc_id=self.pc_var.get(),
                expiry=self.expiry_var.get(),
                notes=self.notes_var.get(),
            )
        except AdminError as exc:
            self._say(str(exc), "bad")
            return
        self.refresh(select_key=row["key"])
        self._say(f"Saved {row['customer']} - press Publish to deliver the change.", "ok")

    def _copy_key(self) -> None:
        if not self.selected:
            return
        key = str(self.selected.get("key") or "")
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(key)
            self.root.update_idletasks()
            self._say(f"Copied {keyfmt.key_hint(key)} to the clipboard.", "ok")
        except Exception as exc:
            self._say(f"Copy failed: {exc}", "bad")

    def _rebind(self) -> None:
        if not self.selected:
            self._say("Select a licence first.", "warn")
            return
        answer = messagebox.askyesno(
            "Rebind this licence",
            "Bind this key to the PC ID in the box?\n\n"
            "The current PC stops unlocking as soon as the change is published.",
            parent=self.root,
        )
        if not answer:
            return
        try:
            row = self.store.rebind(self.selected["key"], self.pc_var.get())
        except AdminError as exc:
            self._say(str(exc), "bad")
            return
        self.refresh(select_key=row["key"])
        self._say("Rebound - press Publish so the customer's PC accepts it.", "ok")

    def _toggle_status(self) -> None:
        if not self.selected:
            self._say("Select a licence first.", "warn")
            return
        revoked = self.selected.get("status") == ledger.STATUS_REVOKED
        question = (
            "Restore this licence?"
            if revoked
            else "Revoke this licence?\n\nThe customer's app refuses to start after the "
                 "next check once this is published."
        )
        if not messagebox.askyesno("Licence status", question, parent=self.root):
            return
        try:
            row = (
                self.store.restore(self.selected["key"])
                if revoked
                else self.store.revoke(self.selected["key"])
            )
        except AdminError as exc:
            self._say(str(exc), "bad")
            return
        self.refresh(select_key=row["key"])
        self._say(f"{row['customer']} is now {row['status']} - press Publish.", "ok")

    def _extend(self, days: int) -> None:
        if not self.selected:
            self._say("Select a licence first.", "warn")
            return
        try:
            if days <= 0:
                row = self.store.update(self.selected["key"], expiry=ledger.LIFETIME)
            else:
                row = self.store.extend(self.selected["key"], days)
        except AdminError as exc:
            self._say(str(exc), "bad")
            return
        self.refresh(select_key=row["key"])
        self._say(f"Expiry is now {row['expiry']} - press Publish.", "ok")

    def _delete(self) -> None:
        if not self.selected:
            self._say("Select a licence first.", "warn")
            return
        name, key = self.selected.get("customer"), self.selected.get("key")
        if not messagebox.askyesno(
            "Delete this licence?",
            f"Step 1 of 2 - delete {name}'s licence {keyfmt.key_hint(key or '')}?\n\n"
            "It disappears from the list, so that PC locks at the next check.",
            parent=self.root,
        ):
            return
        if not messagebox.askyesno(
            "Are you sure?",
            "Step 2 of 2 - this cannot be undone without the key.\n\n"
            f"Copy it down first if you might need it:\n{key}",
            parent=self.root,
        ):
            return
        try:
            self.store.remove(key)
        except AdminError as exc:
            self._say(str(exc), "bad")
            return
        self.selected = None
        self.refresh()
        self._say(f"Deleted {name}'s licence - press Publish to enforce it.", "ok")

    # ------------------------------------------------------------------
    # files / publishing
    # ------------------------------------------------------------------
    def _export(self) -> None:
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="Save the signed licence list",
            defaultextension=".json",
            initialfile="licenses.json",
            filetypes=[("JSON", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            self.store.export(path)
        except (AdminError, OSError) as exc:
            self._say(f"Export failed: {exc}", "bad")
            return
        self._say(f"Wrote {path}.", "ok")

    def _publish(self) -> None:
        settings = self.store.load_git_config()
        if not messagebox.askyesno(
            "Publish the licence list?",
            f"Sign every row and commit {settings['path']} to\n"
            f"{settings['repo']} ({settings['branch']})?\n\n"
            "Every customer's app sees this at its next check.",
            parent=self.root,
        ):
            return
        self._say("Signing and publishing…", "muted")
        self.root.update_idletasks()
        self._in_background(
            lambda: self.store.publish(repo=settings["repo"]), self._published
        )

    def _published(self, result: Dict[str, Any]) -> None:
        if not isinstance(result, dict):
            self._say("Publish failed.", "bad")
            return
        if result.get("ok"):
            self._say(
                f"Published {result.get('rows')} rows - commit "
                f"{str(result.get('commit') or '')[:8]}",
                "ok",
            )
        else:
            self._say(f"Publish failed: {result.get('error')}", "bad")

    def _git_settings(self) -> None:
        settings = self.store.load_git_config()
        dialog = tk.Toplevel(self.root)
        dialog.title("Git settings")
        dialog.configure(bg=COLORS["page"])
        dialog.geometry("520x340")
        dialog.transient(self.root)
        pad = tk.Frame(dialog, bg=COLORS["card"])
        pad.pack(fill="both", expand=True, padx=12, pady=12)
        fields: Dict[str, Any] = {}
        for name, label, secret in (
            ("repo", "Repository (owner/name)", False),
            ("branch", "Branch", False),
            ("path", "Ledger file", False),
            ("token", "GitHub token (contents: write)", True),
        ):
            self._label(pad, label, fg=COLORS["muted"], font=(FONT, 8)).pack(fill="x")
            var = tk.StringVar(value=settings.get(name, ""))
            self._entry(pad, var, show="*" if secret else "").pack(
                fill="x", ipady=5, pady=(2, 8)
            )
            fields[name] = var
        self._label(
            pad,
            "The token is saved in admin_keymaker/git.json (never committed). "
            "Leave it empty to use the MSG_GITHUB_TOKEN environment variable.",
            fg=COLORS["muted"], font=(FONT, 8), justify="left", wraplength=470,
        ).pack(fill="x")

        def commit() -> None:
            self.store.save_git_config(**{name: var.get() for name, var in fields.items()})
            dialog.destroy()
            self._say("Git settings saved.", "ok")

        bar = tk.Frame(pad, bg=COLORS["card"])
        bar.pack(fill="x", side="bottom")
        self._button(bar, "Save", commit, kind="primary").pack(side="right")
        self._button(bar, "Cancel", dialog.destroy).pack(side="right", padx=(0, 8))
        dialog.bind("<Return>", lambda _e: commit())
        dialog.grab_set()

    # ------------------------------------------------------------------
    # threading / main loop
    # ------------------------------------------------------------------
    def _in_background(self, work: Any, done: Any) -> None:
        """Run ``work`` off the UI thread; ``done(result)`` arrives via ``_pump``."""
        self._after_done = done

        def runner() -> None:
            try:
                outcome = work()
            except Exception as exc:  # a publish must never kill the window
                outcome = {"ok": False, "error": str(exc)}
            self._queue.put(outcome)

        threading.Thread(target=runner, name="keymaker-io", daemon=True).start()

    def _pump(self) -> None:
        try:
            while True:
                outcome = self._queue.get_nowait()
                done = getattr(self, "_after_done", None)
                self._after_done = None
                if callable(done):
                    done(outcome)
        except queue.Empty:
            pass
        try:
            if self.root.winfo_exists():
                self.root.after(150, self._pump)
        except Exception:
            pass

    def run(self) -> None:
        """Start the window (returns when the seller closes it)."""
        self.root.mainloop()


def main(argv: Optional[List[str]] = None) -> int:
    """``py -3.12 -m admin_keymaker [--folder DIR]``."""
    parser = argparse.ArgumentParser(description="KeyMaker - Meesho Guard licences")
    parser.add_argument("--folder", default="", help="where clients.json lives")
    args = parser.parse_args(argv)
    KeyMakerApp(folder=args.folder).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
