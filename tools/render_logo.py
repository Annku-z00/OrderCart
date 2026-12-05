"""Render ``ui/logo.svg`` into the raster master ``ui/logo.png``.

The SVG is the design source of truth; the PNG is what ``make_icon.py`` reads to
build ``ui/app.ico`` / ``app.ico`` and what the docs screenshots show.  Chrome
(or Edge) in headless mode does the rendering, so the repo needs no Python SVG
dependency - the browser is already a hard requirement of the app itself
(pywebview/WebView2).

Usage::

    py -3.12 tools/render_logo.py            # 512 px master
    py -3.12 tools/render_logo.py --size 1024
    py -3.12 make_icon.py                    # rebuild the .ico files

Set ``ORDERCART_BROWSER`` to the browser executable to override the lookup.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SVG = ROOT / "ui" / "logo.svg"
PNG = ROOT / "ui" / "logo.png"

BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

PAGE = """<!doctype html>
<meta charset="utf-8">
<style>
  html, body {{ margin: 0; padding: 0; background: rgba(0, 0, 0, 0); }}
  body {{ overflow: hidden; }}
  .stage {{ width: {size}px; height: {size}px; }}
  .stage svg {{ display: block; width: 100%; height: 100%; }}
</style>
<div class="stage">{svg}</div>
"""


def find_browser() -> str:
    """Return the browser executable, or raise a helpful error."""
    env = os.environ.get("ORDERCART_BROWSER")
    if env and Path(env).is_file():
        return env
    for candidate in BROWSER_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    for name in ("chrome", "msedge", "google-chrome", "chromium"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit(
        "No Chrome/Edge found - install one or set ORDERCART_BROWSER to the exe path."
    )


def render(size: int, out: Path) -> None:
    """Screenshot the logo at ``size`` square pixels onto a transparent page."""
    svg_text = SVG.read_text(encoding="utf-8")
    # Drop the XML prolog: inside an HTML document it would be parsed as a
    # comment, and the SVG is validated by the browser either way.
    if svg_text.lstrip().startswith("<?xml"):
        svg_text = svg_text.split("?>", 1)[1].lstrip()

    browser = find_browser()
    with tempfile.TemporaryDirectory(prefix="ordercart-logo-") as tmp:
        tmp_path = Path(tmp)
        page = tmp_path / "logo.html"
        page.write_text(PAGE.format(size=size, svg=svg_text), encoding="utf-8")
        shot = tmp_path / "logo.png"

        command = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--force-device-scale-factor=1",
            f"--window-size={size},{size}",
            "--default-background-color=00000000",
            f"--screenshot={shot}",
            f"--user-data-dir={tmp_path / 'profile'}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            page.as_uri(),
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=120
            )
        except subprocess.TimeoutExpired as exc:  # pragma: no cover - environment
            raise SystemExit(f"browser timed out rendering the logo: {exc}") from exc

        if not shot.is_file():
            tail = (result.stderr or result.stdout or "").strip().splitlines()[-6:]
            raise SystemExit(
                "browser produced no screenshot (exit {}): {}".format(
                    result.returncode, " | ".join(tail)
                )
            )
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(shot, out)


def check(path: Path) -> None:
    """Fail loudly when the render is blank or has a painted background."""
    from PIL import Image

    image = Image.open(path).convert("RGBA")
    width, height = image.size
    corner = image.getpixel((0, 0))
    centre = image.getpixel((width // 2, height // 2))
    if corner[3] != 0:
        raise SystemExit(
            f"{path.name}: background is opaque (corner alpha {corner[3]}) - "
            "the icon would get square corners"
        )
    if centre[3] == 0:
        raise SystemExit(f"{path.name}: the render is empty (transparent centre)")
    print(
        f"ok {path.name}: {width}x{height}, corner alpha 0, centre alpha {centre[3]}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, default=512, help="square pixels (default 512)")
    parser.add_argument("--out", type=Path, default=PNG, help="destination PNG")
    args = parser.parse_args()

    if not SVG.is_file():
        raise SystemExit(f"missing {SVG}")

    started = time.time()
    render(args.size, args.out)
    check(args.out)
    print(f"wrote {args.out} in {time.time() - started:.1f}s")


if __name__ == "__main__":
    sys.exit(main())
