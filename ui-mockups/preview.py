"""Render the real UI to PNG without the desktop app.

Writes ``ui/_preview.html`` — a copy of index.html with a fake
``window.pywebview.api`` (sample orders/accounts) — then screenshots it with
headless Chrome.  Handy for checking a CSS change; delete the generated
_preview.html afterwards.

    python ui-mockups/preview.py [view]
    # view: dashboard | orders | settings | test-image | logs
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

ORDERS = []
NAMES = ["Priya Sharma", "Rakesh Kumar", "punitha", "Anjali Verma", "",
         "S. Meenakshi", "Imran Sheikh", "Divya N", "Karthik R", ""]
for i in range(10):
    oid = "" if i in (2, 5, 8, 9) else "3420026566" + str(347011 - i * 911)
    ORDERS.append({
        "internal_id": str(16742 - i),
        "order_id": oid,
        "name": NAMES[i],
        "address": "12 MG Road, Pune 411001" if oid and i % 3 == 0 else "",
        "status": "OK" if oid else ("FAILED" if i == 9 else "NAME"),
        "timestamp": "2026-11-03 21:40:0%d" % (9 - i),
        "last_scanned": "2026-11-03 21:4%d:02" % (9 - i),
        "ambiguous": i == 2,
        "review_reason": "MULTI: names differ" if i == 2 else "",
    })

# A repeat-customer chat: the app refuses to guess and flags the row.
ORDERS.insert(0, {
    "internal_id": "17116",
    "order_id": "",
    "name": "",
    "address": "",
    "status": "REVIEW",
    "timestamp": "2026-11-04 13:40:00",
    "last_scanned": "2026-11-04 13:40:02",
    "ambiguous": True,
    "review_reason": "REPEAT: 3 ids",
})

MOCK = """
window.pywebview = { api: {
  get_orders: async () => (%s),
  get_whatsapp_accounts: async () => ({ server_ok: true, accounts: [
      { name: "shop-a", label: "Shop A", enabled: true, status: "WORKING", me: "+91 98765 43210", known: true, live: true, contacts: 15805, contacts_syncing: false },
      { name: "shop-b", label: "Shop B", enabled: false, status: "WORKING", me: "+91 90000 11111", known: true, live: true, contacts: 0, contacts_syncing: true },
      { name: "old-phone", label: "Old phone", enabled: false, status: "SCAN_QR_CODE", me: "", known: true, live: true, contacts: 0, contacts_syncing: false }
  ] }),
  save_whatsapp_accounts: async () => ({ ok: true }),
  get_settings: async () => ({ provider: "neonize", base_url: "http://localhost:3001",
      api_key: "x", session_name: "default", collect: "all",
      chat_workers: 4, ocr_workers: 4, version: "1.1.0",
      update: { check_on_start: false }, config_problems: [] }),
  get_failed_info: async () => ({ count: 9 }),
  get_label_settings: async () => ({ brand: "MEESHO", seller_name: "VEER HANUMAN CRAFTS",
      seller_address: "", seller_phone: "", seller_gstin: "", footer: "", copies: 1,
      show_barcode: true }),
  check_connection: async () => ({ ok: true, base_url: "http://localhost:3001" }),
  check_updates: async () => ({ ok: true, disabled: true }),
  get_guard_state: async () => ({ activated: true, trusted: true, code: "ok",
      device_id: "OC-1234-5678-9012", name: "Preview seller", plan: "Lifetime",
      expiry: "", key_hint: "MSH-XXXX-XXXX", status: "active" }),
  get_auto_reply_settings: async () => ({ ok: true, settings: { enabled: false } }),
}};
""" % json.dumps(ORDERS)


def build(view: str) -> pathlib.Path:
    html = (ROOT / "ui/index.html").read_text(encoding="utf-8")
    shim = '<script>\n%s\n</script>\n  <script src="app.js"></script>' % MOCK
    out = html.replace('<script src="app.js"></script>', shim)
    out = out.replace(
        "</body>",
        """<script>
window.addEventListener("load", () => {
  setTimeout(() => {
    [
      "● Python engine connected.",
      "▶ Starting extraction 16700 → 16780",
      "16743: 7 images, OCR 4 of 7 · 1.8s",
      "16742: order id 3420026566347011",
      "16740: WARN MULTI: names differ - 4 orders (list used 'punitha')",
      "16737: ERROR nothing extracted - no order id, no name, no address"
    ].forEach((m) => window.appendLog(m));
    window.updateStats(1204, 1088, 42);
    window.updateProgress(128, 300);
    if ("%s" === "wa-panel") {
      const pill = document.getElementById("btn-accounts-strip");
      if (pill) pill.click();
    } else if ("%s" !== "dashboard") {
      window.switchView("%s");
    }
  }, 200);
});
</script>
</body>""" % (view, view, view))
    path = ROOT / "ui/_preview.html"
    path.write_text(out, encoding="utf-8")
    return path


def splash_html() -> str:
    """The real splash markup, lifted straight out of index.html.

    Copying it by hand drifted as soon as the mark changed, so the preview
    reads the shipped block (from ``#boot-splash`` to the app shell) and only
    wraps it in a page; there is no app.js, so the splash never hides itself.
    """
    html = (ROOT / "ui/index.html").read_text(encoding="utf-8")
    start = html.index('<div class="boot-splash"')
    end = html.index('<div class="app">')
    splash = html[start:end].strip()
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
        '  <meta charset="utf-8" />\n'
        '  <link rel="stylesheet" href="style.css" />\n'
        '</head>\n<body>\n'
        + splash
        + "\n</body>\n</html>\n"
    )


def shoot(view: str, size: tuple[int, int] = (1200, 800)) -> pathlib.Path:
    if view == "splash":
        # The real splash is gone by the time a screenshot is taken, so this
        # renders the shipped markup on its own page (the animation runs until
        # Chrome freezes it at the virtual-time budget).
        (ROOT / "ui/_preview.html").write_text(splash_html(), encoding="utf-8")
    else:
        build(view)
    png = ROOT / "ui-mockups" / ("preview-" + view + ".png")
    url = "file:///" + str(ROOT / "ui/_preview.html").replace("\\", "/").replace(" ", "%20")
    subprocess.run([
        CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
        "--force-device-scale-factor=1", "--virtual-time-budget=6000",
        "--user-data-dir=" + tempfile.mkdtemp(prefix="oc-prev-"),
        "--screenshot=" + str(png), "--window-size=%d,%d" % size,
        url + ("" if view in ("dashboard", "splash") else "?v=" + view),
    ], check=False, capture_output=True)
    return png


if __name__ == "__main__":
    views = [a for a in sys.argv[1:] if "x" not in a]
    sizes = [a for a in sys.argv[1:] if "x" in a]
    window = (1200, 800)
    if sizes:
        width, height = sizes[0].split("x")
        window = (int(width), int(height))
    for name in (views or ["dashboard"]):
        print(shoot(name, window))
