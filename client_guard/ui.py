"""
client_guard/ui.py
==================

The only window a customer ever sees: *activate your copy of OrderCart*.

It is plain ``tkinter`` (already used by ``main_tk.py`` and by the clipboard
fallback in ``main_web.py``, so nothing new ships) styled with the same dark
palette as the PyWebview dashboard - near-black page, lifted panel, off-white
text, one blue accent.  It shows the **PC ID** the seller needs, takes the
licence key, and calls :meth:`Guard.activate` on a worker thread so the window
never freezes on a slow GitHub round-trip.

Three things it deliberately does *not* do
------------------------------------------
* it never calls ``sys.exit`` - the caller decides what a cancelled window means;
* it never trusts its own text - every message comes from the verifier's
  verdict, so the wording stays in one place;
* it never runs on import - :func:`prompt_activation` is the entry point and
  anything without a display simply gets the unlicensed verdict back.
"""

from __future__ import annotations

import queue
import threading
from typing import Any, Dict, Optional

#: The dashboard palette (``ui/style.css`` ``:root``), repeated here because
#: tkinter cannot read CSS and this window is built before the web UI exists.
COLORS = {
    "page": "#08090B",
    "shell": "#0E1013",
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


def _short(text: str, limit: int = 70) -> str:
    """One tidy line for the status strip."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


class ActivationWindow:
    """A small dark window: PC ID, licence key, status, three buttons."""

    def __init__(
        self,
        guard: Any,
        *,
        logger: Any = None,
        parent: Any = None,
        on_done: Optional[Any] = None,
    ) -> None:
        import tkinter as tk

        self.tk = tk
        self.guard = guard
        self.logger = logger
        self.on_done = on_done
        self.verdict: Dict[str, Any] = {}
        self._result: Optional[Dict[str, Any]] = None
        self._queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()

        if parent is not None:
            self.win = tk.Toplevel(parent)
        else:
            self.win = tk.Tk()
        self.win.title("OrderCart - licence")
        self.win.configure(bg=COLORS["page"])
        self.win.resizable(False, False)
        self._center(560, 500)
        self._build()

    # ------------------------------------------------------------------
    def _center(self, width: int, height: int) -> None:
        self.win.update_idletasks()
        try:
            x = max(0, (self.win.winfo_screenwidth() - width) // 2)
            y = max(0, (self.win.winfo_screenheight() - height) // 3)
            self.win.geometry(f"{width}x{height}+{x}+{y}")
        except Exception:
            self.win.geometry(f"{width}x{height}")

    def _label(self, parent: Any, text: str, **kw: Any) -> Any:
        kw.setdefault("bg", COLORS["card"])
        kw.setdefault("fg", COLORS["ink2"])
        kw.setdefault("font", (FONT, 10))
        kw.setdefault("anchor", "w")
        return self.tk.Label(parent, text=text, **kw)

    def _button(self, parent: Any, text: str, command: Any, kind: str = "ghost") -> Any:
        tk = self.tk
        if kind == "primary":
            bg, fg, active = COLORS["blue"], "#FFFFFF", COLORS["blue_hi"]
        else:
            bg, fg, active = COLORS["card2"], COLORS["ink2"], COLORS["input"]
        return tk.Button(
            parent, text=text, command=command, relief="flat", bd=0, bg=bg,
            fg=fg, activebackground=active, activeforeground=fg, cursor="hand2",
            font=(FONT, 10, "bold" if kind == "primary" else "normal"),
            padx=16, pady=8, highlightthickness=0,
        )

    # ------------------------------------------------------------------
    def _build(self) -> None:
        tk = self.tk
        page = tk.Frame(self.win, bg=COLORS["page"])
        page.pack(fill="both", expand=True, padx=14, pady=14)

        card = tk.Frame(page, bg=COLORS["card"], highlightthickness=1,
                        highlightbackground=COLORS["hair"])
        card.pack(fill="both", expand=True)
        pad = tk.Frame(card, bg=COLORS["card"])
        pad.pack(fill="both", expand=True, padx=22, pady=20)

        self._label(pad, "Activate OrderCart", fg=COLORS["ink"],
                    font=(FONT, 17, "bold")).pack(fill="x")
        self._label(pad, "One key, one PC. Paste the key the seller sent you.",
                    fg=COLORS["muted"], font=(FONT, 9)).pack(fill="x", pady=(2, 16))

        # --- PC ID -----------------------------------------------------
        self._label(pad, "THIS PC", fg=COLORS["muted"],
                    font=(FONT, 8, "bold")).pack(fill="x")
        row = tk.Frame(pad, bg=COLORS["card"])
        row.pack(fill="x", pady=(4, 14))
        self.pc_var = tk.StringVar(value=self.guard.pc_id_display or "unavailable")
        tk.Entry(
            row, textvariable=self.pc_var, state="readonly", justify="center",
            readonlybackground=COLORS["input"], fg=COLORS["ink"], relief="flat",
            font=("Consolas", 10), insertbackground=COLORS["ink"],
        ).pack(side="left", fill="x", expand=True, ipady=7)
        self._button(row, "Copy", self._copy_pc).pack(side="left", padx=(8, 0))

        # --- key -------------------------------------------------------
        self._label(pad, "LICENCE KEY", fg=COLORS["muted"],
                    font=(FONT, 8, "bold")).pack(fill="x")
        self.key_var = tk.StringVar()
        self.key_entry = tk.Entry(
            pad, textvariable=self.key_var, justify="center", relief="flat",
            bg=COLORS["input"], fg=COLORS["ink"], insertbackground=COLORS["ink"],
            font=("Consolas", 12), disabledbackground=COLORS["input"],
            disabledforeground=COLORS["ink2"],
        )
        self.key_entry.pack(fill="x", pady=(4, 4), ipady=9)
        self.key_entry.bind("<Return>", lambda _e: self._activate())
        self.key_var.trace_add("write", self._normalise_key)
        self._label(pad, "Looks like MSH-XXXX-XXXX-XXXX-XXXX", fg=COLORS["muted"],
                    font=(FONT, 8)).pack(fill="x")

        # --- status ----------------------------------------------------
        self.status = self._label(pad, "", fg=COLORS["muted"], font=(FONT, 9),
                                  justify="left", wraplength=470)
        self.status.pack(fill="x", pady=(14, 0))
        self.detail = self._label(pad, "", fg=COLORS["muted"], font=(FONT, 8),
                                  justify="left", wraplength=470)
        self.detail.pack(fill="x")

        # --- buttons ---------------------------------------------------
        bar = tk.Frame(pad, bg=COLORS["card"])
        bar.pack(fill="x", side="bottom", pady=(16, 0))
        self.act_btn = self._button(bar, "Activate", self._activate, kind="primary")
        self.act_btn.pack(side="right")
        self.check_btn = self._button(bar, "Check again", self._check)
        self.check_btn.pack(side="right", padx=(0, 8))
        self._button(bar, "Quit", self._cancel).pack(side="left")

        self.win.protocol("WM_DELETE_WINDOW", self._cancel)
        self.win.bind("<Escape>", lambda _e: self._cancel())
        self.key_entry.focus_set()
        self._paint(self.guard.status(check_online=False))

    # ------------------------------------------------------------------
    # Behaviour
    # ------------------------------------------------------------------
    def _normalise_key(self, *_args: Any) -> None:
        """Keep the key upper-case as it is typed (never fight the caret)."""
        raw = self.key_var.get()
        upper = raw.upper()
        if upper != raw:
            self.key_var.set(upper)

    def _copy_pc(self) -> None:
        text = str(self.guard.pc_id_display or "")
        if not text:
            self._say("This PC's hardware id could not be read.", "bad")
            return
        try:
            self.win.clipboard_clear()
            self.win.clipboard_append(text)
            self.win.update_idletasks()
            self._say("PC ID copied - send it to the seller.", "ok")
        except Exception as exc:
            self._say(f"Copy failed: {exc}", "bad")

    def _say(self, message: str, tone: str = "muted") -> None:
        self.status.configure(text=_short(message), fg=COLORS.get(tone, COLORS["muted"]))

    def _paint(self, verdict: Dict[str, Any]) -> None:
        """Render a verdict: one coloured headline plus one muted detail line."""
        from .verifier import CODE_OK

        if not isinstance(verdict, dict):
            return
        self.verdict = dict(verdict)
        code = str(verdict.get("code") or "")
        if verdict.get("unlocked"):
            self._say("This build has no licence key - everything is unlocked.", "warn")
            self.detail.configure(text="")
            return
        if code == CODE_OK:
            left = "lifetime" if verdict.get("lifetime") else (
                f"{verdict.get('days_left')} days left"
                if isinstance(verdict.get("days_left"), int) else "no expiry"
            )
            self._say(f"Active on this PC - {left}.", "ok")
            bits = [f"key {verdict.get('key_hint') or '-'}"]
            if verdict.get("expiry") and verdict.get("expiry") != "lifetime":
                bits.append(f"expires {verdict.get('expiry')}")
            if verdict.get("customer"):
                bits.append(str(verdict.get("customer")))
            online = str(verdict.get("online") or "")
            if online and online not in ("skipped", "offline"):
                bits.append("verified online")
            elif online == "offline":
                bits.append("offline - last check stands")
            self.detail.configure(text=_short(" · ".join(bits)))
            self.key_entry.configure(state="disabled")
            self.key_var.set("")
            self.act_btn.configure(text="Close", command=self._cancel)
            return
        tone = "warn" if code in ("stale", "offline", "not_configured") else "bad"
        self._say(str(verdict.get("reason") or "this copy is not activated"), tone)
        hint = str(verdict.get("key_hint") or "")
        self.detail.configure(text=_short(f"attempted key {hint}" if hint else ""))

    # ------------------------------------------------------------------
    def _busy(self, running: bool, what: str = "") -> None:
        state = "disabled" if running else "normal"
        for button in (self.act_btn, self.check_btn):
            try:
                button.configure(state=state)
            except Exception:
                pass
        if running and what:
            self._say(what, "muted")

    def _in_background(self, work: Any, done: Any) -> None:
        """Run ``work`` off the UI thread and ``done(result)`` back on it."""
        def runner() -> None:
            try:
                outcome = work()
            except Exception as exc:  # never let a thread die on the UI's watch
                outcome = {"code": "error", "licensed": False, "reason": str(exc)}
            self._queue.put(outcome if isinstance(outcome, dict) else {"code": "error"})

        self._after_done = done
        threading.Thread(target=runner, name="msguard-ui", daemon=True).start()

    def _pump(self) -> None:
        """Drain finished background work (the only place the UI is touched)."""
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
            if self.win.winfo_exists():
                self.win.after(120, self._pump)
        except Exception:
            pass

    def _activate(self) -> None:
        key = self.key_var.get().strip()
        if not key:
            self._say("Paste the licence key first.", "warn")
            self.key_entry.focus_set()
            return
        self._busy(True, "Checking the key with the seller's list…")
        self._in_background(lambda: self.guard.activate(key), self._activated)

    def _activated(self, verdict: Dict[str, Any]) -> None:
        self._busy(False)
        self._paint(verdict)
        if verdict.get("licensed"):
            self._result = dict(verdict)
            self._log("info", "licence activated from the activation window")
            try:
                self.win.after(900, self._cancel)
            except Exception:
                pass

    def _check(self) -> None:
        self._busy(True, "Asking the seller's list…")
        self._in_background(lambda: self.guard.status(check_online=True), self._checked)

    def _checked(self, verdict: Dict[str, Any]) -> None:
        self._busy(False)
        self._paint(verdict)

    def _cancel(self) -> None:
        if self._result is None:
            self.verdict = self.verdict or self.guard.status(check_online=False)
        if callable(self.on_done):
            try:
                self.on_done(self._result or self.verdict)
            except Exception:
                pass
        self._log(
            "info",
            "activation window closed (%s)",
            "activated" if self._result else "not activated",
        )
        try:
            self.win.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------------
    def show(self) -> Dict[str, Any]:
        """Run the window modally and return the verdict it settled on."""
        self._after_done = None
        self._pump()
        try:
            if isinstance(self.win, self.tk.Toplevel):
                self.win.grab_set()
                self.win.wait_window()
            else:
                self.win.mainloop()
        except Exception as exc:
            self._log("warning", "activation window failed: %s", exc)
        return dict(self._result or self.verdict or {})

    def _log(self, level: str, message: str, *args: Any) -> None:
        if self.logger is None:
            return
        try:
            writer = getattr(self.logger, level, None) or self.logger.info
            writer(message, *args)
        except Exception:
            pass


def prompt_activation(
    guard: Any,
    *,
    logger: Any = None,
    parent: Any = None,
) -> Dict[str, Any]:
    """Show the activation window (falls back to a plain verdict off-screen)."""
    try:
        window = ActivationWindow(guard, logger=logger, parent=parent)
    except Exception as exc:
        if logger is not None:
            try:
                logger.warning("licence: no window (%s)", exc)
            except Exception:
                pass
        return guard.status(check_online=False)
    return window.show()
