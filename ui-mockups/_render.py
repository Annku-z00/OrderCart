"""Render the three Dashboard mockups to PNG with Pillow.

The HTML files in this folder are the real deliverable (open them in a
browser); this script exists because a headless browser cannot start inside
the agent sandbox.  Drawn at 2x and downsampled for clean edges.
"""
from __future__ import annotations

from PIL import Image, ImageDraw, ImageFont

S = 2  # supersampling factor
W, H = 1200, 800

FONTS = {
    ("ui", "r"): r"C:\Windows\Fonts\segoeui.ttf",
    ("ui", "s"): r"C:\Windows\Fonts\seguisb.ttf",
    ("ui", "b"): r"C:\Windows\Fonts\segoeuib.ttf",
    ("mono", "r"): r"C:\Windows\Fonts\consola.ttf",
    ("mono", "b"): r"C:\Windows\Fonts\consolab.ttf",
    ("icon", "r"): r"C:\Windows\Fonts\segmdl2.ttf",
}
_cache: dict[tuple[str, str, int], ImageFont.FreeTypeFont] = {}


def font(size: int, weight: str = "r", kind: str = "ui") -> ImageFont.FreeTypeFont:
    key = (kind, weight, size)
    if key not in _cache:
        path = FONTS.get((kind, weight)) or FONTS[(kind, "r")]
        _cache[key] = ImageFont.truetype(path, int(size * S))
    return _cache[key]


class C:
    def __init__(self, bg: str) -> None:
        self.img = Image.new("RGB", (W * S, H * S), bg)
        self.d = ImageDraw.Draw(self.img)

    # ---- primitives -------------------------------------------------
    def rect(self, x, y, w, h, fill=None, outline=None, r=0, lw=1) -> None:
        box = [x * S, y * S, (x + w) * S, (y + h) * S]
        if r:
            self.d.rounded_rectangle(box, radius=r * S, fill=fill, outline=outline, width=int(lw * S))
        else:
            self.d.rectangle(box, fill=fill, outline=outline, width=int(lw * S))

    def line(self, x0, y0, x1, y1, color, w=1) -> None:
        self.d.line([x0 * S, y0 * S, x1 * S, y1 * S], fill=color, width=max(1, int(w * S)))

    def txt(self, x, y, s, size=13, color="#FFFFFF", w="r", kind="ui", anchor="lm", track=0) -> float:
        f = font(size, w, kind)
        if track:
            cx = x * S
            for ch in s:
                self.d.text((cx, y * S), ch, font=f, fill=color, anchor="lm")
                cx += self.d.textlength(ch, font=f) + track * S
            return cx / S
        self.d.text((x * S, y * S), s, font=f, fill=color, anchor=anchor)
        return x

    def tw(self, s, size=13, w="r", kind="ui", track=0) -> float:
        f = font(size, w, kind)
        n = self.d.textlength(s, font=f) / S
        return n + track * len(s) if track else n

    def icon(self, x, y, ch, size=17, color="#5C6270") -> None:
        self.txt(x, y, ch, size=size, color=color, kind="icon", anchor="mm")

    def dot(self, x, y, r, color) -> None:
        self.d.ellipse([(x - r) * S, (y - r) * S, (x + r) * S, (y + r) * S], fill=color)

    def tag(self, x, y, text, fg, bg, size=11, pad=8, h=18) -> float:
        wid = self.tw(text, size) + pad * 2
        self.rect(x, y - h / 2, wid, h, fill=bg, r=h / 2)
        self.txt(x + pad, y, text, size=size, color=fg)
        return wid

    def save(self, path: str) -> None:
        self.img.resize((W, H), Image.LANCZOS).save(path)


# ---------------------------------------------------------------------
# shared palette
# ---------------------------------------------------------------------
DARK = dict(bg="#0B0C0F", rail="#101116", panel="#14161B", panel2="#181A21",
            line="#1D2027", line2="#191C22", text="#EDEFF3", dim="#858B99",
            faint="#5C6270", amber="#F5C451", lime="#B9DD7E", coral="#FF8A8A",
            lilac="#B68DF5")

GLYPHS = {
    "dash": "\uE80F", "orders": "\uE8FD", "labels": "\uE8EC", "image": "\uE722",
    "logs": "\uE756", "gear": "\uE713", "folder": "\uE838", "refresh": "\uE72C",
    "search": "\uE721", "play": "\uE768", "pause": "\uE769", "stop": "\uE71A",
    "check": "\uE73E", "warn": "\uE7BA", "copy": "\uE8C8", "export": "\uE8B7",
    "grid": "\uF0E2",
}


# =====================================================================
# OPTION A — Ops Console
# =====================================================================
def render_a(path: str) -> None:
    p = DARK
    c = C(p["bg"])

    # --- rail
    c.rect(0, 0, 64, H, fill=p["rail"])
    c.line(63.5, 0, 63.5, H, p["line"])
    c.rect(15, 12, 34, 34, fill=p["amber"], r=9)
    c.txt(32, 29.5, "OC", size=13, color="#0B0C0F", w="b", anchor="mm")

    items = [("dash", 58, True), ("orders", 100, False), ("labels", 142, False), ("image", 184, False)]
    for key, y, active in items:
        if active:
            c.rect(13, y, 38, 38, fill="#2A2416", r=9)
            c.rect(0, y + 10, 2.5, 18, fill=p["amber"], r=1)
            col = p["amber"]
        else:
            col = p["faint"]
        c.icon(32, y + 19, GLYPHS[key], size=17, color=col)

    for key, y in (("logs", 674), ("gear", 716)):
        c.icon(32, y + 19, GLYPHS[key], size=17, color=p["faint"])
    c.rect(18, 762, 28, 28, fill=p["panel2"], outline=p["line"], r=14)
    c.txt(32, 776, "SA", size=10.5, color=p["dim"], w="b", anchor="mm")

    # --- topbar
    c.line(64, 49.5, W, 49.5, p["line"])
    c.txt(82, 25, "Dashboard", size=14.5, color=p["text"], w="s")
    c.txt(166, 25.5, "/  run", size=12, color=p["faint"])

    # right side buttons
    x = 1182
    for label, wid in (("Logs", 56), ("Open output folder", 132)):
        x -= wid
        c.rect(x, 11, wid, 28, outline=p["line"], r=7)
        c.txt(x + wid / 2, 25, label, size=11.5, color=p["dim"], anchor="mm")
        x -= 8

    c.dot(455, 25, 3, p["lime"])
    c.d.text((466 * S, 25 * S), "Engine idle", font=font(11.5), fill=p["dim"], anchor="lm")

    # --- runner
    c.rect(64, 50, W - 64, 76, fill=p["panel"])
    c.line(64, 125.5, W, 125.5, p["line"])

    def field(x, label, value):
        c.txt(x, 64, label.upper(), size=9.5, color=p["faint"], w="b", track=0.9)
        c.rect(x, 72, 104, 30, fill=p["bg"], outline=p["line"], r=7)
        c.txt(x + 9, 87.5, value, size=12.5, color=p["text"], kind="mono")

    field(18, "From", "16700")
    c.txt(132, 87.5, "→", size=12, color=p["faint"])
    field(143, "To", "16780")

    def toggle(x, label, on):
        c.rect(x, 72, 118, 30, outline=p["line"], r=7)
        c.rect(x + 10, 79, 26, 15, fill="#3A3222" if on else "#2A2D36", r=8)
        c.dot(x + (16.5 if not on else 29.5), 86.5, 5.5, p["amber"] if on else "#6B7280")
        c.txt(x + 44, 87.5, label, size=11.5, color=p["dim"])

    toggle(262, "Dry run", True)
    toggle(390, "Reprocess", False)

    c.rect(524, 72, 152, 34, fill=p["amber"], r=8)
    c.icon(540, 89, GLYPHS["play"], size=11, color="#0B0C0F")
    c.txt(552, 89, "RUN", size=12.5, color="#0B0C0F", w="b", track=0.3)
    c.txt(582, 89, "81 chats", size=12.5, color="#4A3B12")
    for i, (label, x, wid) in enumerate((("Pause", 686, 66), ("Stop", 760, 60))):
        c.rect(x, 72, wid, 34, outline=p["line"], r=8)
        c.icon(x + 16, 89, GLYPHS["pause" if i == 0 else "stop"], size=10, color=p["dim"])
        c.txt(x + 26, 89, label, size=11.5, color=p["dim"])

    # progress (right) — bar sits left of the ETA text so nothing overlaps
    eta_w = c.tw("ETA 4m 12s", 11)
    c.txt(1182, 89, "ETA 4m 12s", size=11, color=p["faint"], anchor="rm")
    bar_x2 = 1182 - eta_w - 14
    c.rect(bar_x2 - 170, 87, 170, 4, fill="#23262E", r=2)
    c.rect(bar_x2 - 170, 87, 73, 4, fill=p["amber"], r=2)
    c.txt(bar_x2 - 170 - 10, 89, "/ 300", size=12, color=p["faint"], kind="mono", anchor="rm")
    c.txt(bar_x2 - 170 - 10 - c.tw("/ 300", 12, kind="mono") - 6, 89, "128",
          size=15, color=p["text"], kind="mono", w="b", anchor="rm")

    # --- body: left column
    LX, LW = 82, 744
    # stats strip
    c.rect(LX, 138, LW, 58, fill=p["panel"], outline=p["line"], r=8)
    stats = [("SCANNED", "1,204", "#5C6270"), ("EXTRACTED", "1,088", p["lime"]),
             ("REVIEW", "42", p["amber"]), ("FAILED", "9", p["coral"])]
    for i, (label, val, col) in enumerate(stats):
        x = LX + i * (LW / 4)
        if i:
            c.line(x, 138, x, 196, p["line"])
        c.txt(x + 12, 158, label, size=9.5, color=p["faint"], w="b", track=0.9)
        c.txt(x + 12, 178, val, size=16, color=p["text"], kind="mono", w="b")
        c.dot(x + LW / 4 - 16, 168, 2.5, col)

    # live queue panel
    TY = 208
    c.rect(LX, TY, LW, 576, fill=p["panel"], outline=p["line"], r=8)
    c.txt(LX + 14, TY + 20, "LIVE QUEUE", size=10.5, color=p["dim"], w="b", track=1.4)
    c.txt(LX + 100, TY + 20, "latest 9 of 1,204", size=10.5, color=p["faint"], kind="mono")
    c.txt(LX + LW - 14, TY + 20, "auto-scroll  ▾", size=10.5, color=p["faint"], anchor="rm")
    c.line(LX, TY + 39.5, LX + LW, TY + 39.5, p["line"])

    cols = [(LX, 96, "INTERNAL"), (LX + 96, 190, "ORDER ID"), (LX + 286, 340, "CUSTOMER"),
            (LX + LW - 118, 118, "STATUS")]
    for x, _, label in cols:
        c.txt(x + 14, TY + 54, label, size=9, color=p["faint"], w="b", track=0.9)
    c.line(LX, TY + 66.5, LX + LW, TY + 66.5, p["line2"])

    rows = [
        ("16742", "3420026566347011", "Priya Sharma", "ok", "extracted", True),
        ("16741", "3420026566180921", "Rakesh Kumar", "ok", "extracted", True),
        ("16740", "—", "punitha", "rev", "review · no id", False),
        ("16739", "3420026565900277", "Anjali Verma", "ok", "extracted", False),
        ("16738", "3420026565710843", "—", "ok", "extracted", False),
        ("16737", "—", "—", "bad", "failed", False),
        ("16736", "3420026565410778", "S. Meenakshi", "ok", "extracted", False),
        ("16735", "—", "—", "emp", "empty chat", False),
        ("16734", "3420026565120934", "Imran Sheikh", "ok", "extracted", False),
    ]
    y = TY + 67
    for rid, oid, name, kind, label, is_new in rows:
        if is_new:
            c.rect(LX + 1, y, LW - 2, 35, fill="#1A1A16")
            c.rect(LX + 1, y, 2, 35, fill=p["amber"])
        c.txt(LX + 14, y + 17.5, rid, size=11.5, color=p["text"], kind="mono", w="b")
        c.txt(LX + 110, y + 17.5, oid, size=11.5,
              color="#CFD4DE" if oid != "—" else p["faint"], kind="mono")
        c.txt(LX + 300, y + 17.5, name, size=12, color=p["dim"] if name != "—" else p["faint"])
        col = {"ok": p["lime"], "rev": p["amber"], "bad": p["coral"], "emp": "#3A3E48"}[kind]
        tcol = {"ok": p["dim"], "rev": p["amber"], "bad": p["coral"], "emp": p["faint"]}[kind]
        c.dot(LX + LW - 118, y + 17.5, 2.5, col)
        c.txt(LX + LW - 108, y + 17.5, label, size=11, color=tcol)
        c.line(LX, y + 34.5, LX + LW, y + 34.5, p["line2"])
        y += 35

    c.line(LX, TY + 576 - 32.5, LX + LW, TY + 576 - 32.5, p["line"])
    c.txt(LX + 14, TY + 576 - 16, "1 screenshot = 1 order", size=10.5, color=p["faint"])
    c.txt(LX + 152, TY + 576 - 16, "·   43% of batch", size=10.5, color=p["faint"])
    c.txt(LX + 246, TY + 576 - 16, "·   2 accounts queued", size=10.5, color=p["faint"])

    # --- right column
    RX, RW = 838, 344
    c.rect(RX, 138, RW, 150, fill=p["panel"], outline=p["line"], r=8)
    c.txt(RX + 14, 158, "CURRENT CHAT · SHOP A", size=9.5, color=p["faint"], w="b", track=1.1)
    c.txt(RX + 14, 192, "16743", size=26, color=p["text"], kind="mono", w="b")
    x = RX + 14
    for label, on in (("Images 4 / 7", True), ("OCR 1.8s", False), ("3420026…7011", False)):
        wid = c.tw(label, 10.5) + 14
        c.rect(x, 204, wid, 19, fill="#221E14" if on else p["panel2"],
               outline="#4A3B12" if on else p["line"], r=5)
        c.txt(x + 7, 213.5, label, size=10.5, color=p["amber"] if on else p["dim"])
        x += wid + 5
    for i in range(5):
        c.rect(RX + 14 + i * 64, 236, 60, 3, fill=p["lime"] if i < 2 else (p["amber"] if i == 2 else "#23262E"), r=1.5)
    c.txt(RX + 14, 254, "Text ✓  ·  7 images", size=11, color=p["faint"])
    c.txt(RX + RW - 14, 254, "00:12", size=11, color=p["faint"], kind="mono", anchor="rm")

    # activity
    AY = 300
    c.rect(RX, AY, RW, 484, fill=p["panel"], outline=p["line"], r=8)
    c.txt(RX + 14, AY + 20, "ACTIVITY", size=10.5, color=p["dim"], w="b", track=1.4)
    c.txt(RX + RW - 14, AY + 20, "filter", size=10.5, color=p["faint"], anchor="rm")
    c.line(RX, AY + 39.5, RX + RW, AY + 39.5, p["line"])

    log = [
        ("21:41:02", "16743: 7 images, OCR 1 of 7", "g"),
        ("21:41:01", "16742: order id 3420…7011", "g"),
        ("21:40:58", "16742: name Priya Sharma", "g"),
        ("21:40:55", "16740: WARN MULTI: names differ", "y"),
        ("21:40:54", "16740: 4 orders, name 'punitha'", "g"),
        ("21:40:49", "16737: ERROR nothing extracted", "r"),
        ("21:40:47", "16737: no id, no name, no address", "d"),
        ("21:40:44", "16736: order id 3420…0778", "g"),
        ("21:40:41", "16735: empty chat — skipped", "d"),
        ("21:40:38", "16734: order id 3420…0934", "g"),
        ("21:40:35", "16733: written to master list", "g"),
        ("21:40:30", "engine: Google Lens · 2.1s avg", "d"),
    ]
    colors = {"g": "#9AA0AE", "y": "#E4B84F", "r": "#F08A8A", "d": "#4C515D"}
    y = AY + 58
    for t, msg, k in log:
        c.txt(RX + 14, y, t, size=10.5, color="#4C515D", kind="mono")
        c.txt(RX + 74, y, msg, size=10.5, color=colors[k], kind="mono")
        y += 19

    c.save(path)


# =====================================================================
# OPTION B — The List
# =====================================================================
def render_b(path: str) -> None:
    p = DARK
    c = C(p["bg"])

    # titlebar
    c.rect(0, 0, W, 44, fill=p["rail"])
    c.line(0, 43.5, W, 43.5, p["line"])
    c.rect(14, 10, 24, 24, fill=p["amber"], r=6)
    c.txt(26, 22.5, "OC", size=10, color="#0B0C0F", w="b", anchor="mm")
    c.txt(46, 22, "OrderCart", size=12.5, color=p["text"], w="s")
    c.rect(128, 11, 128, 22, fill=p["panel"], outline=p["line"], r=5)
    c.txt(137, 22, "master_list.txt", size=11.5, color=p["dim"], kind="mono")
    c.dot(272, 22, 2.5, p["lime"])
    c.txt(280, 22, "saved 21:41", size=11, color=p["faint"])

    x = W - 14
    for label in ("Settings", "Export Excel", "Orders view"):
        wid = c.tw(label, 11) + 20
        x -= wid
        c.rect(x, 9, wid, 26, outline=p["line"], r=6)
        c.txt(x + 10, 22, label, size=11, color=p["dim"])
        x -= 8

    # toolbar
    c.line(0, 94.5, W, 94.5, p["line"])
    tabs = [("All", "1204", True), ("Needs review", "42", False), ("Failed", "9", False), ("Empty", "23", False)]
    x = 14
    for label, n, on in tabs:
        lw = c.tw(label, 11.5)
        nw = c.tw(n, 9.5) + 10
        wid = lw + nw + 26
        if on:
            c.rect(x, 58, wid, 28, fill="#22252C", r=6)
            c.txt(x + 11, 72.5, label, size=11.5, color=p["text"])
            c.rect(x + wid - nw - 8, 66, nw, 13, fill=p["dim"], r=3)
            c.txt(x + wid - nw - 8 + nw / 2, 72.5, n, size=9.5, color="#0B0C0F", w="b", anchor="mm")
        else:
            c.txt(x + 11, 72.5, label, size=11.5, color=p["dim"])
            c.rect(x + wid - nw - 8, 66, nw, 13, fill="#22252C", r=3)
            c.txt(x + wid - nw - 8 + nw / 2, 72.5, n, size=9.5, color=p["faint"], anchor="mm")
        x += wid + 4

    c.rect(520, 59, 250, 29, fill=p["panel"], outline=p["line"], r=6)
    c.icon(530, 73.5, GLYPHS["search"], size=10, color=p["faint"])
    c.txt(546, 73.5, "Search id / order id / name", size=11.5, color=p["faint"])

    # run box
    c.rect(900, 59, 82, 29, fill=p["bg"], outline=p["line"], r=6)
    c.txt(908, 73.5, "16700", size=11.5, color=p["text"], kind="mono")
    c.txt(988, 73.5, "→", size=11, color=p["faint"])
    c.rect(998, 59, 82, 29, fill=p["bg"], outline=p["line"], r=6)
    c.txt(1006, 73.5, "16780", size=11.5, color=p["text"], kind="mono")
    c.rect(1092, 59, 94, 29, fill=p["amber"], r=6)
    c.icon(1104, 73.5, GLYPHS["play"], size=10, color="#0B0C0F")
    c.txt(1114, 73.5, "RUN", size=11.5, color="#0B0C0F", w="b")

    # editor
    c.rect(0, 94, 58, 529, fill="#0E0F13")
    c.line(57.5, 94, 57.5, 623, p["line"])
    rows = [
        ("16734", "3420026565120934", "ok", "ok", ""),
        ("16735", "", "emp", "no message", ""),
        ("16736", "3420026565410778", "ok", "ok", ""),
        ("16737", "", "bad", "nothing extracted", ""),
        ("16738", "3420026565710843", "ok", "ok", ""),
        ("16739", "3420026565900277", "rev", "MULTI: names differ", ""),
        ("16740", "3420026", "edit", "correcting…", "edit"),
        ("16741", "3420026566180921", "ok", "ok", ""),
        ("16742", "3420026566347011", "ok", "ok", ""),
        ("16743", "Priya Sharma", "scan", "scanning 4/7", "name"),
        ("16744", "", "queued", "queued", ""),
        ("16745", "", "queued", "queued", ""),
        ("16746", "", "queued", "queued", ""),
        ("16747", "", "queued", "queued", ""),
        ("16748", "", "queued", "queued", ""),
    ]
    # header
    c.txt(72, 108, "INTERNAL", size=9, color=p["faint"], w="b", track=0.9)
    c.txt(160, 108, "VALUE", size=9, color=p["faint"], w="b", track=0.9)
    c.txt(1050, 108, "CHECK", size=9, color=p["faint"], w="b", track=0.9)
    c.line(58, 121.5, W, 121.5, p["line"])

    y = 122
    for rid, val, kind, note, extra in rows:
        bg = {"rev": "#1A1810", "edit": "#1A1722"}.get(kind)
        if bg:
            c.rect(58, y, W - 58, 31, fill=bg)
            c.rect(58, y, 2, 31, fill=p["amber"] if kind == "rev" else p["lilac"])
        # baseline alignment keeps the 10.5px gutter and the 11.5px id on one line
        c.txt(50, y + 20.5, rid, size=10.5, color="#3E434E", kind="mono", anchor="rs")
        c.txt(72, y + 20.5, rid, size=11.5, color=p["text"], kind="mono", w="b", anchor="ls")

        if kind == "scan" and val:
            c.txt(160, y + 20.5, val, size=12, color="#A9B0BF", anchor="ls")
            c.txt(160 + c.tw(val, 12) + 8, y + 20.5, "name fallback", size=10, color=p["faint"], anchor="ls")
        elif val:
            c.txt(160, y + 20.5, val, size=11.5, color="#CFD4DE", kind="mono", anchor="ls")
            if extra == "edit":
                cx = 160 + c.tw(val, 11.5, kind="mono")
                c.rect(cx + 1, y + 8, 1.4, 15, fill=p["amber"])
        else:
            c.txt(160, y + 20.5, "—  empty", size=11.5, color="#3E434E", kind="mono", anchor="ls")

        fg = {"ok": p["faint"], "emp": p["faint"], "bad": p["coral"], "rev": p["amber"],
              "edit": p["lilac"], "scan": p["lime"], "queued": p["faint"]}[kind]
        dcol = {"ok": p["lime"], "emp": "#3A3E48", "bad": p["coral"], "rev": p["amber"],
                "edit": p["lilac"], "scan": p["lime"], "queued": "#3A3E48"}[kind]
        c.dot(1050, y + 15.5, 2.5, dcol)
        c.txt(1058, y + 15.5, note, size=10.5, color=fg)
        c.line(58, y + 30.5, W, y + 30.5, "#14161B")
        y += 31

    # dock
    c.rect(0, 623, W, 150, fill=p["panel"])
    c.line(0, 623.5, W, 623.5, p["line"])
    c.dot(18, 637, 3, p["amber"])
    c.txt(28, 637, "LIVE LOG — SHOP A · CHAT 16743", size=10.5, color=p["dim"], w="b", track=1.1)
    c.line(0, 646.5, W, 646.5, p["line"])
    log = [
        ("21:41:02", "16743: 7 images, OCR 4 of 7 · 1.8s", "g"),
        ("21:41:01", "16742: order id 3420026566347011 → master list line 16742", "g"),
        ("21:40:55", "16740: WARN MULTI: names differ - 4 orders (list used 'punitha')", "y"),
        ("21:40:49", "16737: ERROR nothing extracted - no order id, no name, no address", "r"),
    ]
    colors = {"g": "#9AA0AE", "y": "#E4B84F", "r": "#F08A8A"}
    yy = 662
    for t, msg, k in log:
        c.txt(14, yy, t, size=10.5, color="#4C515D", kind="mono")
        c.txt(72, yy, msg, size=10.5, color=colors[k], kind="mono")
        yy += 19

    # statusbar
    c.rect(0, 773, W, 27, fill=p["rail"])
    c.line(0, 773.5, W, 773.5, p["line"])
    x = 14
    for num, label in (("1,204", "lines"), ("1,088", "filled"), ("42", "review"), ("23", "empty")):
        c.txt(x, 787, num, size=10.5, color=p["dim"], w="b")
        x += c.tw(num, 10.5, w="b") + 4
        c.txt(x, 787, label, size=10.5, color=p["faint"])
        x += c.tw(label, 10.5) + 14
    c.txt(x, 787, "·   layout: index", size=10.5, color=p["faint"])
    c.dot(1096, 787, 2.5, p["lime"])
    c.txt(1104, 787, "Shop A · WORKING", size=10.5, color=p["faint"])

    c.save(path)


# =====================================================================
# OPTION C — Daylight
# =====================================================================
def render_c(path: str) -> None:
    bg, card, line, line2 = "#F6F6F2", "#FFFFFF", "#E6E6DE", "#EFEFE8"
    text, dim, faint = "#17181C", "#6B707C", "#9AA0A8"
    green, green_t = "#1F7A5C", "#EAF4EF"
    amber, amber_t = "#B26B00", "#FBF2E2"
    red, red_t = "#C23B3B", "#FBEDED"
    c = C(bg)

    # sidebar
    c.rect(0, 0, 222, H, fill=card)
    c.line(221.5, 0, 221.5, H, line)
    c.rect(18, 18, 30, 30, fill=green, r=8)
    c.txt(33, 33.5, "OC", size=12, color="#FFFFFF", w="b", anchor="mm")
    c.txt(56, 30, "OrderCart", size=14, color=text, w="s")
    c.txt(56, 46, "WhatsApp extractor", size=10, color=faint)

    nav = [("dash", "Dashboard", True), ("orders", "Orders", False), ("labels", "Labels", False),
           ("image", "Test image", False)]
    y = 66
    for key, label, on in nav:
        if on:
            c.rect(12, y, 198, 34, fill=green_t, r=7)
        c.icon(28, y + 17, GLYPHS[key], size=15, color=green if on else dim)
        c.txt(46, y + 17, label, size=12.5, color=green if on else dim, w="s" if on else "r")
        y += 37

    c.txt(18, y + 18, "SYSTEM", size=9.5, color=faint, w="b", track=1.2)
    y += 36
    for key, label in (("logs", "Logs"), ("gear", "Settings")):
        c.icon(28, y + 17, GLYPHS[key], size=15, color=dim)
        c.txt(46, y + 17, label, size=12.5, color=dim)
        y += 37

    c.rect(12, 736, 198, 38, fill=card, outline=line, r=8)
    c.dot(28, 755, 3, green)
    c.txt(38, 755, "Shop A · WORKING", size=11.5, color=dim)

    # header
    c.txt(248, 34, "Good evening — ready to collect", size=20, color=text, w="s")
    c.txt(248, 56, "2 WhatsApp accounts connected · master list has 1,204 lines", size=12.5, color=dim)
    c.rect(926, 22, 136, 30, fill=card, outline=line, r=7)
    c.dot(942, 37, 3, green)
    c.txt(952, 37, "Engine idle", size=11.5, color=dim)
    c.rect(1072, 22, 102, 30, fill=card, outline=line, r=7)
    c.txt(1123, 37, "Open folder", size=11.5, color=text, w="s", anchor="mm")

    # run card
    c.rect(248, 72, 926, 92, fill=card, outline=line, r=12)
    def field(x, label, value):
        c.txt(x, 88, label.upper(), size=9.5, color=faint, w="b", track=0.9)
        c.rect(x, 98, 104, 34, fill="#FCFCFA", outline=line, r=8)
        c.txt(x + 10, 115.5, value, size=13, color=text, kind="mono")
    field(264, "Start ID", "16700")
    c.txt(376, 115, "→", size=12, color=faint)
    field(390, "End ID", "16780")

    def toggle(x, label, on):
        c.rect(x, 102, 28, 16, fill=green if on else "#DCDCD4", r=8)
        c.dot(x + (14 if on else 16), 110, 6, "#FFFFFF")
        c.txt(x + 36, 110, label, size=11.5, color=dim)
    toggle(520, "Dry run", True)
    toggle(612, "Reprocess", False)

    c.rect(1090, 98, 68, 34, fill=card, outline=line, r=8)
    c.txt(1124, 115.5, "Stop", size=11.5, color=text, anchor="mm")
    c.rect(998, 98, 84, 34, fill=card, outline=line, r=8)
    c.txt(1040, 115.5, "Pause", size=11.5, color=text, anchor="mm")
    c.rect(880, 98, 108, 34, fill=green, r=8)
    c.icon(894, 115, GLYPHS["play"], size=10, color="#FFFFFF")
    c.txt(904, 115.5, "RUN 81", size=12.5, color="#FFFFFF", w="b")

    # progress line inside run card
    c.txt(264, 146, "128 of 300", size=11, color=text, w="s")
    c.rect(336, 143.5, 560, 5, fill="#ECECE6", r=2.5)
    c.rect(336, 143.5, 240, 5, fill=green, r=2.5)
    c.txt(908, 146, "43% · about 4 min left", size=11, color=dim)
    c.txt(908 + c.tw("43% · about 4 min left", 11) + 10, 146, "·  chat 16743 · Shop A", size=11, color=faint)

    # stats
    c.rect(248, 180, 926, 78, fill=card, outline=line, r=12)
    stats = [("SCANNED", "1,204", text, "chats in list"),
             ("EXTRACTED", "1,088", green, "order ids found"),
             ("NEEDS REVIEW", "42", amber, "name / multi flags"),
             ("FAILED", "9", red, "nothing extracted")]
    for i, (label, val, col, sub) in enumerate(stats):
        x = 248 + i * (926 / 4)
        if i:
            c.line(x, 180, x, 258, line2)
        c.txt(x + 16, 200, label, size=9.5, color=faint, w="b", track=0.9)
        c.txt(x + 16, 224, val, size=21, color=col, w="s")
        c.txt(x + 16, 243, sub, size=10.5, color=faint)

    # table card
    c.rect(248, 274, 614, 504, fill=card, outline=line, r=12)
    c.txt(264, 296, "Recent orders", size=13, color=text, w="s")
    c.txt(362, 296, "latest 7", size=11, color=faint)
    c.rect(680, 285, 108, 26, fill=card, outline=line, r=6)
    c.txt(734, 298, "Needs review · 42", size=10.5, color=dim, anchor="mm")
    c.rect(794, 285, 52, 26, fill=card, outline=line, r=6)
    c.txt(820, 298, "View all", size=10.5, color=dim, anchor="mm")
    c.line(248, 317.5, 862, 317.5, line2)

    # header
    c.txt(264, 333, "INTERNAL", size=9, color=faint, w="b", track=0.9)
    c.txt(352, 333, "ORDER ID", size=9, color=faint, w="b", track=0.9)
    c.txt(532, 333, "CUSTOMER", size=9, color=faint, w="b", track=0.9)
    c.txt(742, 333, "STATUS", size=9, color=faint, w="b", track=0.9)
    c.line(248, 345.5, 862, 345.5, line2)

    rows = [
        ("16742", "3420026566347011", "Priya Sharma", "ok", "extracted"),
        ("16741", "3420026566180921", "Rakesh Kumar", "ok", "extracted"),
        ("16740", "—", "punitha", "rev", "MULTI: names differ"),
        ("16739", "3420026565900277", "Anjali Verma", "ok", "extracted"),
        ("16738", "3420026565710843", "—", "ok", "extracted"),
        ("16737", "—", "—", "bad", "failed"),
        ("16736", "3420026565410778", "S. Meenakshi", "ok", "extracted"),
    ]
    y = 346
    for rid, oid, name, kind, label in rows:
        c.txt(264, y + 19, rid, size=12, color=text, kind="mono", w="b")
        c.txt(352, y + 19, oid, size=12, color="#5C6270" if oid != "—" else faint, kind="mono")
        c.txt(532, y + 19, name, size=12.5, color=dim if name != "—" else faint)
        tw = c.tw(label, 11) + 16
        tagx = 846 - tw
        if kind == "ok":
            c.tag(tagx, y + 19, label, green, green_t)
        elif kind == "rev":
            c.tag(tagx, y + 19, label, amber, amber_t)
        else:
            c.tag(tagx, y + 19, label, red, red_t)
        c.line(248, y + 37.5, 862, y + 37.5, line2)
        y += 38

    # right: review queue
    c.rect(878, 274, 296, 190, fill=card, outline=line, r=12)
    c.txt(894, 296, "Needs review", size=12.5, color=text, w="s")
    c.tag(1096, 296, "42", amber, amber_t, size=10.5, pad=7, h=18)
    c.line(878, 313.5, 1174, 313.5, line2)
    revs = [("16740", "MULTI: names differ — 4 orders"),
            ("16733", "MULTI: name missing — 2 orders"),
            ("16721", "TRUNC: 342187 (7 digits)")]
    y = 314
    for rid, why in revs:
        c.txt(894, y + 18, rid, size=11.5, color=text, kind="mono", w="b")
        c.txt(894, y + 33, why, size=10.5, color=faint)
        c.rect(1122, y + 15, 38, 24, fill=card, outline=line, r=6)
        c.txt(1141, y + 27, "Fix", size=10.5, color=dim, anchor="mm")
        c.line(878, y + 45.5, 1174, y + 45.5, line2)
        y += 46

    # right: activity
    c.rect(878, 480, 296, 298, fill=card, outline=line, r=12)
    c.txt(894, 502, "Live activity", size=12.5, color=text, w="s")
    c.line(878, 519.5, 1174, 519.5, line2)
    log = [("21:41", "16742 extracted", " 3420…7011", "g"),
           ("21:41", "16743: OCR 4 of 7", "", "d"),
           ("21:40", "16740 flagged: names differ", "", "y"),
           ("21:40", "16737 nothing extracted", "", "r"),
           ("21:40", "16736 extracted", " 3420…0778", "g"),
           ("21:40", "16735: empty chat, skipped", "", "d"),
           ("21:40", "16734 extracted", " 3420…0934", "g")]
    cols = {"g": green, "y": amber, "r": red, "d": dim}
    y = 536
    for t, msg, tail, k in log:
        c.txt(894, y, t, size=10.5, color=faint, kind="mono")
        c.txt(930, y, msg, size=10.5, color=cols[k])
        if tail:
            c.txt(930 + c.tw(msg, 10.5) + 2, y, tail, size=10.5, color="#5C6270", kind="mono")
        y += 20

    c.save(path)


if __name__ == "__main__":
    import os

    here = os.path.dirname(os.path.abspath(__file__))
    render_a(os.path.join(here, "a-ops-console.png"))
    render_b(os.path.join(here, "b-the-list.png"))
    render_c(os.path.join(here, "c-daylight.png"))
    print("ok")
