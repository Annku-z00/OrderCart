"""
keymaker/gui.py
===============

Optional tiny desktop front end for KeyMaker - ``keymaker gui``.

The CLI is the primary interface; this window is a convenience layer over the
exact same :class:`~keymaker.store.ClientStore` methods, so the two can never
disagree.  It uses tkinter (part of the Python distribution) and follows the
OrderCart dark palette so the seller does not get a jarring white window.

Nothing here is required for the tool to work: if tkinter is missing the CLI
still runs every command.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Dict, Optional

from . import __version__, gitops, releases
from .store import Client, ClientStore, KeyMakerError, PLANS
# Palette shared with ui/style.css so the two tools look like one product.
BG = "#0E1013"
PANEL = "#191C22"
CARD = "#20242C"
INPUT = "#1B1E24"
TEXT = "#E7EAF0"
MUTED = "#8A92A0"
BLUE = "#3B82F6"
AMBER = "#F59E0B"
RED = "#F87171"
GREEN = "#34D399"
LINE = "#2A2F39"

STATUS_COLOR = {"active": GREEN, "expired": AMBER, "revoked": RED}


class AddClientDialog(tk.Toplevel):
    """Small modal form for a new client.  ``result`` is a dict or None."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self.title("Add client")
        self.configure(bg=BG, padx=18, pady=16)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: Optional[Dict[str, str]] = None

        self._vars = {
            "name": tk.StringVar(),
            "contact": tk.StringVar(),
            "plan": tk.StringVar(value="monthly"),
            "notes": tk.StringVar(),
        }
        rows = [
            ("Name *", "name"),
            ("Phone / e-mail", "contact"),
            ("Notes", "notes"),
        ]
        for row, (label, key) in enumerate(rows):
            tk.Label(self, text=label, bg=BG, fg=MUTED).grid(
                row=row, column=0, sticky="w", pady=6
            )
            entry = ttk.Entry(self, textvariable=self._vars[key], width=34)
            entry.grid(row=row, column=1, sticky="ew", pady=6, padx=(10, 0))
            if key == "name":
                entry.focus_set()

        tk.Label(self, text="Plan", bg=BG, fg=MUTED).grid(
            row=3, column=0, sticky="w", pady=6
        )
        plan = ttk.Combobox(
            self, textvariable=self._vars["plan"], values=list(PLANS),
            state="readonly", width=31,
        )
        plan.grid(row=3, column=1, sticky="ew", pady=6, padx=(10, 0))

        buttons = tk.Frame(self, bg=BG)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(
            side="right", padx=(8, 0)
        )
        ttk.Button(
            buttons, text="Create", style="Accent.TButton", command=self._save
        ).pack(side="right")

        self.bind("<Return>", lambda _event: self._save())
        self.bind("<Escape>", lambda _event: self.destroy())
        self.wait_visibility()
        self.wait_window(self)

    def _save(self) -> None:
        name = self._vars["name"].get().strip()
        if not name:
            messagebox.showwarning("Add client", "A name is required.", parent=self)
            return
        self.result = {
            "name": name,
            "contact": self._vars["contact"].get().strip(),
            "plan": self._vars["plan"].get(),
            "notes": self._vars["notes"].get().strip(),
        }
        self.destroy()


class KeyDialog(tk.Toplevel):
    """Show a freshly issued key once, with a copy button."""

    def __init__(self, parent: tk.Misc, name: str, key: str) -> None:
        super().__init__(parent)
        self.title("Licence key")
        self.configure(bg=BG, padx=20, pady=18)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        tk.Label(
            self, text=f"Licence key for {name}", bg=BG, fg=TEXT,
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w")
        tk.Label(
            self, text="Shown once. Only its SHA-256 hash is stored.",
            bg=BG, fg=MUTED,
        ).pack(anchor="w", pady=(2, 12))

        field = tk.Entry(
            self, font=("Consolas", 16), justify="center", width=26,
            bg=INPUT, fg=TEXT, insertbackground=TEXT, relief="flat",
        )
        field.insert(0, key)
        field.configure(state="readonly")
        field.pack(fill="x", ipady=10)

        buttons = tk.Frame(self, bg=BG)
        buttons.pack(fill="x", pady=(14, 0))
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons, text="Copy key", style="Accent.TButton",
            command=lambda: self._copy(key),
        ).pack(side="right", padx=(0, 8))
        self.bind("<Escape>", lambda _event: self.destroy())
        self.wait_window(self)

    def _copy(self, key: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(key)
        self.update_idletasks()
        messagebox.showinfo("Copied", "The licence key is on the clipboard.", parent=self)


class KeyMakerApp(tk.Tk):
    """The window: a client table plus the actions KeyMaker offers."""

    def __init__(self, store: ClientStore, *, enable_git: bool = True) -> None:
        super().__init__()
        self.store = store
        self.enable_git = enable_git
        self.title(f"OrderCart KeyMaker {__version__}")
        self.geometry("1100x640")
        self.minsize(900, 520)
        self.configure(bg=BG)
        self._style()
        self._build()
        self.refresh()

    # -- look ------------------------------------------------------------

    def _style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            ".", background=BG, foreground=TEXT, fieldbackground=INPUT,
            bordercolor=LINE, lightcolor=LINE, darkcolor=LINE,
        )
        style.configure(
            "TButton", background=CARD, foreground=TEXT, padding=(12, 7),
            borderwidth=0, focusthickness=0,
        )
        style.map("TButton", background=[("active", "#2B313C")])
        style.configure(
            "Accent.TButton", background=BLUE, foreground="#FFFFFF",
            padding=(14, 7), borderwidth=0,
        )
        style.map("Accent.TButton", background=[("active", "#2F6FD8")])
        style.configure(
            "Danger.TButton", background="#3A1F23", foreground="#FCA5A5",
            padding=(12, 7), borderwidth=0,
        )
        style.configure(
            "Treeview", background=PANEL, fieldbackground=PANEL,
            foreground=TEXT, rowheight=29, borderwidth=0,
        )
        style.configure(
            "Treeview.Heading", background=CARD, foreground=MUTED,
            padding=(8, 7), relief="flat", borderwidth=0,
        )
        style.map(
            "Treeview", background=[("selected", "#1E3A5F")],
            foreground=[("selected", TEXT)],
        )
        style.map("Treeview.Heading", background=[("active", CARD)])
        style.configure("TEntry", padding=6)
        style.configure("TCombobox", padding=4)
        self.option_add("*TCombobox*Listbox*Background", PANEL)
        self.option_add("*TCombobox*Listbox*Foreground", TEXT)

    # -- layout ----------------------------------------------------------

    def _build(self) -> None:
        header = tk.Frame(self, bg=BG)
        header.pack(fill="x", padx=20, pady=(18, 4))

        tk.Label(
            header, text="KeyMaker", bg=BG, fg=TEXT,
            font=("Segoe UI", 18, "bold"),
        ).pack(side="left")
        tk.Label(
            header, text="  licences · releases", bg=BG, fg=MUTED,
            font=("Segoe UI", 10),
        ).pack(side="left", pady=(8, 0))

        self.alert_label = tk.Label(
            header, text="", bg=BG, fg=AMBER, font=("Segoe UI", 10, "bold")
        )
        self.alert_label.pack(side="right", pady=(8, 0))

        toolbar = tk.Frame(self, bg=BG)
        toolbar.pack(fill="x", padx=20, pady=(6, 10))
        actions = [
            ("+ Add client", self.on_add, "Accent.TButton"),
            ("New key", self.on_generate, "TButton"),
            ("Extend", self.on_extend, "TButton"),
            ("Reset device", self.on_reset, "TButton"),
            ("Bind device", self.on_bind, "TButton"),
            ("Revoke", self.on_revoke, "TButton"),
            ("Restore", self.on_restore, "TButton"),
            ("Publish", self.on_publish, "TButton"),
            ("Export CSV", self.on_export, "TButton"),
            ("Delete", self.on_delete, "Danger.TButton"),
        ]
        for text, command, style in actions:
            ttk.Button(toolbar, text=text, command=command, style=style).pack(
                side="left", padx=(0, 8)
            )

        columns = ("name", "plan", "status", "expires", "days", "device", "contact", "id")
        headings = {
            "name": "NAME", "plan": "PLAN", "status": "STATUS",
            "expires": "EXPIRES", "days": "LEFT", "device": "DEVICE",
            "contact": "CONTACT", "id": "ID",
        }
        widths = {
            "name": 210, "plan": 80, "status": 90, "expires": 110,
            "days": 55, "device": 130, "contact": 180, "id": 90,
        }
        frame = tk.Frame(self, bg=BG)
        frame.pack(fill="both", expand=True, padx=20, pady=(0, 10))
        self.tree = ttk.Treeview(
            frame, columns=columns, show="headings", selectmode="browse"
        )
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(
                column, width=widths[column],
                anchor="w" if column in ("name", "device", "contact", "id") else "center",
            )
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda _event: self.on_details())

        self.tree.tag_configure("expired", foreground=AMBER)
        self.tree.tag_configure("revoked", foreground=RED)

        self.status = tk.Label(
            self, text="", bg=BG, fg=MUTED, anchor="w", font=("Segoe UI", 9)
        )
        self.status.pack(fill="x", padx=22, pady=(0, 12))

    # -- helpers ---------------------------------------------------------

    def selected(self) -> Optional[Client]:
        selection = self.tree.selection()
        return self.store.get(selection[0]) if selection else None

    def require(self) -> Optional[Client]:
        client = self.selected()
        if client is None:
            messagebox.showinfo("KeyMaker", "Select a client first.", parent=self)
        return client

    def refresh(self) -> None:
        """Reload the table from the store (the single source of truth)."""
        for item in self.tree.get_children():
            self.tree.delete(item)
        for client in self.store.list_clients():
            left = self.store.days_left(client)
            expires = client.expires_at or "lifetime"
            self.tree.insert(
                "", "end", iid=client.id,
                values=(
                    client.name, client.plan, self.store.effective_status(client),
                    expires, "-" if left is None else left,
                    client.device_id or "-", client.contact or "-", client.id,
                ),
                tags=(self.store.effective_status(client),),
            )
        counts = self.store.summary()
        self.status.configure(
            text=(
                f"{counts['total']} clients · active {counts['active']} · "
                f"expiring 7d {counts['expiring']} · expired {counts['expired']} · "
                f"revoked {counts['revoked']}   |   home: {self.store.home}"
            )
        )
        soon = self.store.expiring(7)
        if soon:
            self.alert_label.configure(
                text=f"{len(soon)} expiring within 7 days", fg=AMBER
            )
        elif self.store.expired():
            self.alert_label.configure(
                text=f"{len(self.store.expired())} expired", fg=RED
            )
        else:
            self.alert_label.configure(text="All licences current", fg=GREEN)

    def _commit(self, message: str) -> None:
        """Re-sign the ledger, auto-commit, then offer to push (mirrors the CLI).

        The ledger refresh is **not** optional git sugar: it has to happen even
        with ``--no-git``, because it is the file the customer's app reads.  A
        GUI ``Revoke`` that committed ``clients.json`` alone left the published
        list saying *active*, so the key kept working until the seller also ran
        ``keymaker publish`` by hand.
        """
        self.refresh()
        paths = [self.store.clients_path]
        try:
            ledger = self.store.refresh_ledger()
        except Exception as exc:  # never lose the change over a ledger write
            messagebox.showwarning(
                "Licence ledger not updated",
                "The change was saved, but the published licence ledger could "
                f"not be re-signed:\n\n{exc}\n\n"
                "Run Publish to fix it, or revoke again after fixing the keypair.",
                parent=self,
            )
        else:
            if ledger is not None:
                paths.append(ledger)
        if not self.enable_git:
            self._warn_if_unpushed()
            return
        result = gitops.commit(self.store.home, paths, message)
        if result.ok and not result.skipped:
            if messagebox.askyesno(
                "Push changes?",
                f"Committed locally: \"{message}\"\n\n"
                "The customer's app downloads the licence list from GitHub, so "
                "the key only works after this push.\n\nPush now?",
                parent=self,
            ):
                pushed = gitops.push(self.store.home)
                if not pushed.ok:
                    messagebox.showwarning(
                        "Push failed", pushed.detail, parent=self
                    )
        elif not result.ok:
            messagebox.showwarning(
                "Git commit failed", result.detail, parent=self
            )
        self._warn_if_unpushed()

    def _warn_if_unpushed(self) -> None:
        """Say it out loud when the published ledger only exists on this PC.

        ``git push`` is a prompt, not a guarantee: cancelling it - or running
        with ``--no-git`` - leaves a perfectly valid, perfectly invisible
        ledger.  The customer then pastes a key that KeyMaker just issued and
        reads *"that licence key is not in the seller's list"*, which is what a
        non-pushed commit at ``keymaker/licenses.json`` looks like from their
        side.  A warning here costs one dialog and removes that whole class of
        support question.
        """
        if not self.store.ledger_path.exists():
            return
        pending = gitops.ahead(self.store.home, [self.store.ledger_path])
        if not pending:
            return
        messagebox.showwarning(
            "Licence list not on the internet yet",
            f"{pending} KeyMaker commit(s) are still local, so the licence "
            "list at\n\n"
            "https://raw.githubusercontent.com/"
            f"{releases.DEFAULT_REPO}/main/keymaker/"
            f"{self.store.ledger_path.name}\n\n"
            "is still the old one. A customer who pastes a new key now gets "
            "*\"that licence key is not in the seller's list\"* until this is "
            "pushed.\n\nRun Publish and accept the push prompt, or push by hand.",
            parent=self,
        )

    def _run(self, action, success: str, after=None) -> None:
        """One try/except wrapper so a store error never kills the window."""
        try:
            action()
        except KeyMakerError as exc:
            messagebox.showwarning("KeyMaker", str(exc), parent=self)
            return
        except Exception as exc:  # defensive: report, never crash the UI
            messagebox.showerror("KeyMaker", f"Unexpected error: {exc}", parent=self)
            return
        if after is not None:
            after()  # show the new key *before* the git/push prompts
        self._commit(success)

    # -- actions ---------------------------------------------------------

    def on_add(self) -> None:
        dialog = AddClientDialog(self)
        if not dialog.result:
            return
        data = dialog.result
        holder: Dict[str, Any] = {}

        def action() -> None:
            client, key = self.store.add_client(
                data["name"], contact=data["contact"], plan=data["plan"],
                notes=data["notes"],
            )
            holder["client"], holder["key"] = client, key

        self._run(
            action,
            f"Add client: {data['name']}",
            after=lambda: holder.get("key")
            and KeyDialog(self, holder["client"].name, holder["key"]),
        )

    def on_generate(self) -> None:
        client = self.require()
        if client is None:
            return
        holder: Dict[str, Any] = {}

        def action() -> None:
            holder["client"], holder["key"] = self.store.generate_key(client.id)

        self._run(
            action,
            f"Generate key: {client.name}",
            after=lambda: holder.get("key")
            and KeyDialog(self, holder["client"].name, holder["key"]),
        )

    def on_extend(self) -> None:
        client = self.require()
        if client is None:
            return
        days = simpledialog.askinteger(
            "Extend licence",
            f"Add how many days to {client.name}?",
            initialvalue=30, minvalue=1, maxvalue=3650, parent=self,
        )
        if not days:
            return
        expiry: Dict[str, str] = {}

        def action() -> None:
            _, text = self.store.extend(client.id, days=days)
            expiry["value"] = text

        self._run(action, f"Extended: {client.name} to {expiry.get('value', '?')}")

    def on_reset(self) -> None:
        client = self.require()
        if client is None:
            return
        new_key = messagebox.askyesno(
            "Reset device",
            f"Clear the device binding for {client.name}?\n\n"
            "Also issue a new key? (Choose No to keep the current key.)",
            parent=self,
        )
        holder: Dict[str, Any] = {}

        def action() -> None:
            key = None
            if new_key:
                holder["client"], key = self.store.reset_device(client.id, new_key=True)
            else:
                holder["client"], _ = self.store.reset_device(client.id)
            holder["key"] = key

        self._run(
            action,
            f"Device reset: {client.name}",
            after=lambda: holder.get("key")
            and KeyDialog(self, holder["client"].name, holder["key"]),
        )

    def on_bind(self) -> None:
        """Bind the selected client's key to the machine the customer named."""
        client = self.require()
        if client is None:
            return
        device = simpledialog.askstring(
            "Bind device",
            f"Paste the device id {client.name} sent from OrderCart\n"
            "(Settings -> Copy device id):",
            initialvalue=client.device_id or "",
            parent=self,
        )
        if not device:
            return

        def action() -> None:
            self.store.bind_device(client.id, device)

        self._run(action, f"Bind device: {client.name}")

    def on_revoke(self) -> None:
        client = self.require()
        if client is None:
            return
        if not messagebox.askyesno(
            "Revoke licence",
            f"Revoke {client.name}? The app will refuse this licence.",
            parent=self,
        ):
            return
        self._run(lambda: self.store.revoke(client.id), f"Revoked: {client.name}")

    def on_restore(self) -> None:
        client = self.require()
        if client is None:
            return
        holder: Dict[str, Any] = {}

        def action() -> None:
            holder["client"] = self.store.restore(client.id)

        self._run(action, f"Restored: {client.name}")
        restored = holder.get("client")
        if restored and self.store.effective_status(restored) == "expired":
            messagebox.showinfo(
                "Restored",
                f"{restored.name} is no longer revoked, but the licence "
                f"expired on {restored.expires_at}. Extend it to activate.",
                parent=self,
            )

    def on_publish(self) -> None:
        """Sign every client into ``licenses.json`` - the file the app reads.

        This is the one action that switches a customer's app from *offline
        signature only* to the live online check: once the ledger is pushed,
        ``Revoke`` here reaches every machine on its next start.  It is not tied
        to a selected row, so it works with an empty table too (that writes a
        valid empty ledger and removes a stale one from the URL).
        """
        holder: Dict[str, Any] = {}

        def action() -> None:
            holder["path"] = self.store.publish_ledger()
            holder["entries"] = self.store.ledger_entries()

        self._run(action, "Published licence ledger")

        path = holder.get("path")
        if path is None:
            return
        entries = holder.get("entries") or []
        messagebox.showinfo(
            "Licence ledger published",
            "\n".join(
                [
                    f"Signed {len(entries)} key(s).",
                    "",
                    f"File:   {path}",
                    f"Key id: {self.store.key_id}",
                    "",
                    "OrderCart downloads it from:",
                    "https://raw.githubusercontent.com/"
                    f"{releases.DEFAULT_REPO}/main/keymaker/{path.name}",
                    "",
                    "A revoke or restore here reaches every customer machine on",
                    "its next start - no rebuild, no new key.",
                ]
            ),
            parent=self,
        )

    def on_delete(self) -> None:
        client = self.require()
        if client is None:
            return
        name = client.name
        if not messagebox.askyesno(
            "Delete client",
            f"Permanently delete {name}?\n\nThis removes the record and its "
            "key hash. The git history keeps the old version.",
            parent=self,
        ):
            return
        self._run(lambda: self.store.delete(client.id), f"Deleted client: {name}")

    def on_export(self) -> None:
        default = self.store.home / "exports" / (
            "clients-" + self.store.clock().strftime("%Y%m%d-%H%M%S") + ".csv"
        )
        path = filedialog.asksaveasfilename(
            title="Export clients",
            initialdir=str(default.parent),
            initialfile=default.name,
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv"), ("All files", "*.*")],
            parent=self,
        )
        if not path:
            return
        try:
            target = self.store.export_csv(path)
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc), parent=self)
            return
        messagebox.showinfo("Export complete", f"Wrote {target}", parent=self)

    def on_details(self) -> None:
        """Double-click: read-only view of everything except the key."""
        client = self.require()
        if client is None:
            return
        lines = [
            f"ID:        {client.id}",
            f"Name:      {client.name}",
            f"Contact:   {client.contact or '-'}",
            f"Plan:      {client.plan}",
            f"Status:    {self.store.effective_status(client)}",
            f"Expires:   {client.expires_at or 'lifetime'}",
            f"Device:    {client.device_id or 'not activated'}",
            f"Created:   {client.created_at}",
            f"Key:       {client.key_hint or 'no key'}",
            f"Hash:      {client.key_hash[:24] + '...' if client.key_hash else '-'}",
            "",
            "Notes:",
            client.notes or "(none)",
        ]
        messagebox.showinfo(f"{client.name} ({client.id})", "\n".join(lines), parent=self)


def run(store: ClientStore, *, enable_git: bool = True) -> None:
    """Open the window.  Called by ``keymaker gui``."""
    app = KeyMakerApp(store, enable_git=enable_git)
    app.mainloop()
