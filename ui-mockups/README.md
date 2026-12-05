# ui-mockups — design work + a preview tool

Everything here is **not** part of the app build (`OrderCart.spec` bundles only `ui/`).

## `preview.py` — screenshot the real UI without the desktop app

Writes `ui/_preview.html` (a copy of `index.html` with a fake `window.pywebview.api`
holding sample orders / accounts), screenshots it with headless Chrome and saves the
PNG here. Use it to check a CSS change without launching PyWebView:

```powershell
py -3.12 ui-mockups\preview.py dashboard
py -3.12 ui-mockups\preview.py orders settings test-image logs
py -3.12 ui-mockups\preview.py splash                  # the boot screen
py -3.12 ui-mockups\preview.py dashboard orders 1440x900   # pick the window size
```

Delete `ui/_preview.html` afterwards (the script leaves it behind).

Headless Chrome needs process/pipe access the DSH file sandbox denies, so run
the script unsandboxed (or it silently keeps the previous PNG).

## The design exploration (kept for context)

`compare.html`, `a-ops-console.*`, `b-the-list.*`, `c-daylight.*` and `_render.py` are
the three directions that were proposed before the redesign: A (ops console) was built,
the current look is that structure in the final dark theme.

## The shipped screens

`preview-dashboard.png`, `preview-orders.png`, `preview-settings.png`,
`preview-test-image.png`, `preview-logs.png` — the app at 1440 × 900 (its default
window size) with sample data, both left columns visible.
