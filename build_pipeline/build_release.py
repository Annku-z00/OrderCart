#!/usr/bin/env python
"""build_pipeline/build_release.py
=================================

One command turns this source tree into the customer download::

    py -3.12 build_pipeline/build_release.py

What it produces::

    dist/OrderCart/                     the plug-and-play folder
        OrderCart.exe                   custom icon, --onedir (never --onefile)
        OrderCart.exe.config            the .NET loadFromRemoteSources switch
        asset_manifest.json             SHA-256 of the UI + guard modules
        README.txt                      the customer's three steps
        VERSION / build_info.json
        _internal/                      runtime, native .pyd units, ui/, DLLs,
                                        plus a second asset_manifest.json for
                                        installs upgraded by an old updater
    dist/OrderCart_v<version>_Win64.zip  max-deflate archive of that folder
    dist/OrderCart_Portable_v<version>.zip
                                        the same payload under the legacy
                                        OrderCart_Portable/ root - installs
                                        older than 2.3.0 only accept this name
    dist/SHA256SUMS.txt                 <sha256>  <zip> per archive (the
                                        in-app updater's format)
    build/verify_extract/               the ZIP, extracted and smoke-tested
    build/release/build_release_report.json

The stages are the ones already proven in this repository
(``tools/build_portable.py`` + ``tools/obfuscate_code.py`` +
``OrderCart_protected.spec``); this driver runs them against a *release*
layout instead of the legacy ``dist/OrderCart_Portable/`` one, and adds what a
customer download needs:

1. **Preflight** - 64-bit Python 3.11+, the spec, the .NET config, PyInstaller,
   Nuitka, node/npx; refuses ``PYTHONOPTIMIZE`` (``-OO`` breaks pycparser ->
   pythonnet -> pywebview, see ``OrderCart_protected.spec``).
2. **Protection pass** - every first-party module obfuscated (docstrings,
   asserts, comments, debug logs stripped; sensitive strings encrypted) and the
   UI minified, into ``build_protected/`` - the source tree is never touched.
3. **Front-end hardening** - ``javascript-obfuscator`` (control-flow
   flattening, string array with RC4, self-defending, console output removed,
   globals *not* renamed because Python calls them through ``evaluate_js``),
   then ``node --check`` plus an explicit check that every bridge entry point
   is still there; CSS/HTML comments stripped.  A production build **fails**
   when node/npx is missing or a script cannot be obfuscated;
   ``--allow-js-fallback`` is the debug escape.
4. **Native compilation** - Nuitka turns every first-party unit (licence,
   guard, hwid, OCR, parser, ...) into a ``.pyd``; no ``.py``/``.pyc`` of ours
   survives.  ``--skip-native`` is a debug switch.
5. **PyInstaller** - ``OrderCart_protected.spec``, ``--onedir --noconsole``,
   UPX off, ``optimize=0`` (the spec documents why), every hidden import and
   data file (neonize, cryptography, pythonnet/clr_loader, certifi, ui/).
6. **Assembly** - the release folder, VC++ runtime DLLs, README.txt, the asset
   manifest for the runtime integrity check.
7. **Audit** - no first-party source/bytecode, no ``config.yaml``, no keys, no
   tests, no dev paths, the required files present.  A leak fails the build.
8. **Archive** - max-deflate ZIP (one ``OrderCart/`` root) + ``SHA256SUMS.txt``.
9. **Verification** - the ZIP is extracted to ``build/verify_extract/`` and
   ``OrderCart.exe --self-test`` must pass there: data folder initialises,
   config/resume DB/bundled UI/licence core all work, no dev path anywhere.
   A GUI smoke test opens the real window when no OrderCart is already running.

Flags::

    --skip-native     ship obfuscated .pyc instead of Nuitka .pyd (debug only;
                      requires ORDERCART_ALLOW_SKIP_NATIVE=1)
    --allow-js-fallback
                      keep the in-tree minifier when javascript-obfuscator
                      cannot run (debug only; never publish)
    --no-zip          stop after the audit (no archive, no verification)
    --keep-stage      keep build/release/ for inspection
    --no-gui-verify   never open the window during verification
    --gui-verify      open the window even if another OrderCart is running
    --stage-only      stop after PyInstaller (no assembly/audit/zip)
    --version X.Y.Z   override the version (default: updater.APP_VERSION)
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PIPELINE_DIR = Path(__file__).resolve().parent
ROOT = PIPELINE_DIR.parent

#: Reuse the proven stages (obfuscation, Nuitka, PyInstaller, audit helpers).
for _extra_path in (ROOT / "tools", ROOT):
    if str(_extra_path) not in sys.path:
        sys.path.insert(0, str(_extra_path))

import build_portable as bp  # noqa: E402  (the in-repo release machinery)
import integrity  # noqa: E402  (asset-manifest builder, one implementation)

APP_NAME = "OrderCart"
#: The root folder of the compatibility archive.  Older installs (<= 2.2.0)
#: expect ``OrderCart_Portable/`` inside a ``OrderCart_Portable_v*.zip``.
LEGACY_ROOT = f"{APP_NAME}_Portable"
BUILD = ROOT / "build" / "release"
STAGE = BUILD / "pyinstaller_dist"
WORK = BUILD / "pyinstaller_work"
PROTECTED = ROOT / "build_protected"
DIST = ROOT / "dist"
RELEASE = DIST / APP_NAME
VERIFY = ROOT / "build" / "verify_extract"
LOG_PATH = BUILD / "build_release.log"
REPORT_PATH = BUILD / "build_release_report.json"

#: ``javascript-obfuscator`` is fetched through npx; pinning the major version
#: keeps a build reproducible without a package.json in the repo.
JS_OBFUSCATOR = "javascript-obfuscator@4"

#: Functions Python calls through ``evaluate_js``.  They must stay **global and
#: unrenamed** in the obfuscated bundle: the obfuscator runs with
#: ``--rename-globals false`` and this list is asserted afterwards, because a
#: renamed ``appendLog`` would silently break every push from the worker.
BRIDGE_GLOBALS = (
    "appendLog",
    "updateStats",
    "updateProgress",
    "setRunning",
    "setUpdateInfo",
    "updateDownloadStarted",
    "updateDownloadProgress",
    "updateDownloadFailed",
    "updateApplying",
    "loadOrders",
    "onWhatsAppLinked",
    "prependRecentOrder",
)

#: VC++ runtime DLLs a clean Windows 10 install may not have.  PyInstaller
#: usually bundles ``VCRUNTIME140.dll`` from the interpreter, the rest are
#: copied here so a customer never sees "missing msvcp140.dll".
VC_RUNTIME_DLLS = (
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "msvcp140.dll",
    "concrt140.dll",
    "vccorlib140.dll",
)

#: Prefixes of the modules a tampered copy must refuse to start with (see
#: integrity.py).  UI assets are *not* critical on purpose: an antivirus that
#: rewrites a byte must not brick an order run, a patched licence module must.
#: ``integrity`` and ``updater`` are included because a patched preflight or
#: update verifier is the first thing an attacker would target.
CRITICAL_PREFIXES = (
    "client_guard",
    "msguard",
    "licence",
    "integrity",
    "updater",
)

_STARTED = time.time()
_STATE: Dict[str, Any] = {
    "version": "",
    "javascript": "skipped",
    "native": [],
    "bytecode": [],
    "vc_runtime": [],
    "problems": [],
}


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def _ensure_build_dir() -> None:
    BUILD.mkdir(parents=True, exist_ok=True)


def _log(message: str = "") -> None:
    """Print and append to ``build/release/build_release.log``."""
    print(message, flush=True)
    try:
        _ensure_build_dir()
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(message + "\n")
    except OSError:  # pragma: no cover - a locked log must not stop the build
        pass


def _step(number: int, total: int, title: str) -> None:
    _log(f"\n=== [{number}/{total}] {title} ===")


def _fail(message: str) -> "None":
    """Print a hard failure and stop the build (nothing was published)."""
    _log(f"\nBUILD FAILED: {message}")
    raise SystemExit(1)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _mb(path: Path) -> str:
    try:
        return f"{path.stat().st_size / (1024 * 1024):.1f} MB"
    except OSError:
        return "?"


def _run(
    command: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: int = 3600,
    stream: bool = False,
) -> subprocess.CompletedProcess:
    """Run a command, echoing it to the build log; raise on a non-zero exit."""
    printable = " ".join(str(part) for part in command)
    _log(f"$ {printable}")
    completed = subprocess.run(
        [str(part) for part in command],
        cwd=str(cwd or ROOT),
        env=env,
        text=True,
        capture_output=not stream,
        timeout=timeout,
        creationflags=0x08000000 if os.name == "nt" else 0,  # CREATE_NO_WINDOW
    )
    if completed.returncode != 0:
        tail = (completed.stdout or "")[-3000:]
        raise RuntimeError(f"command failed ({completed.returncode}): {printable}\n{tail}")
    return completed


def _which(*names: str) -> Optional[str]:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def _app_version(override: str = "") -> str:
    """``updater.APP_VERSION`` (the single source of truth), SemVer-checked."""
    value = str(override or bp.APP_VERSION or "").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", value):
        _fail(f"the release version is not SemVer: {value!r}")
    return value


def _ordercart_running() -> bool:
    """Is a real OrderCart.exe open right now (it owns the WhatsApp session)?"""
    if os.name != "nt":
        return False
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq OrderCart.exe", "/NH"],
            text=True,
            capture_output=True,
            timeout=20,
            creationflags=0x08000000,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover
        return False
    return "OrderCart.exe" in (completed.stdout or "")


# ---------------------------------------------------------------------------
# 1. Preflight
# ---------------------------------------------------------------------------
def preflight(*, need_native: bool) -> None:
    if sys.version_info < (3, 11):
        _fail(f"Python 3.11+ is required (this is {sys.version.split()[0]})")
    if sys.maxsize <= 2**32:
        _fail("a 64-bit Python is required")

    if sys.flags.optimize:
        _fail(
            f"this interpreter runs with -O/-OO (optimize={sys.flags.optimize}); "
            "-OO breaks pycparser -> pythonnet -> pywebview - rebuild with a plain "
            "py -3.12 (clear PYTHONOPTIMIZE)"
        )
    if (os.environ.get("PYTHONOPTIMIZE") or "").strip():
        _fail("PYTHONOPTIMIZE is set - clear it and rebuild")

    missing = [
        module
        for module in ("PyInstaller", "webview")
        if importlib.util.find_spec(module) is None
    ]
    if need_native and importlib.util.find_spec("nuitka") is None:
        missing.append("nuitka")
    if missing:
        _fail("missing build dependency: " + ", ".join(missing))

    if not bp.SPEC.is_file():
        _fail(f"missing PyInstaller spec: {bp.SPEC}")
    if not (ROOT / "OrderCart.exe.config").is_file():
        _fail("missing OrderCart.exe.config (the .NET loadFromRemoteSources switch)")
    for required in ("main_web.py", "ui/index.html", "ui/app.js", "ui/style.css"):
        if not (ROOT / required).is_file():
            _fail(f"missing source file: {required}")

    node = _which("node", "node.exe")
    npx = _which("npx", "npx.cmd")
    _log(f"python      : {sys.version.split()[0]} ({'64-bit' if sys.maxsize > 2**32 else '32-bit'})")
    _log(f"project     : {ROOT}")
    _log(f"PyInstaller : {__import__('PyInstaller').__version__}")
    _log(f"Nuitka      : {'available' if importlib.util.find_spec('nuitka') else 'MISSING'}")
    _log(f"node / npx  : {node or 'MISSING'} / {npx or 'MISSING'}")
    if not (node and npx):
        _log("!! node/npx not found - the front-end hardening step will fail "
             "unless --allow-js-fallback is set (debug builds only)")


# ---------------------------------------------------------------------------
# 2. Protection pass (source -> build_protected/)
# ---------------------------------------------------------------------------
def protection_pass() -> Any:
    """Obfuscate the sources + minify the UI into ``build_protected/``."""
    bp.PROTECTED = PROTECTED
    protector = bp._load_protector()
    bp.protection_pass(protector)
    return protector


# ---------------------------------------------------------------------------
# 3. Front-end hardening
# ---------------------------------------------------------------------------
def _strip_css_comments(text: str) -> str:
    """Remove ``/* ... */`` comments and blank lines from our own stylesheet."""
    without = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    lines = [line.rstrip() for line in without.splitlines()]
    return "\n".join(line for line in lines if line.strip()) + "\n"


def _strip_html_comments(text: str) -> str:
    """Remove HTML comments (conditional comments are left alone)."""
    without = re.sub(r"<!--(?!\[if).*?-->", "", text, flags=re.S)
    lines = [line.rstrip() for line in without.splitlines()]
    return "\n".join(line for line in lines if line.strip()) + "\n"


def _obfuscator_options() -> List[str]:
    """The javascript-obfuscator settings this UI can survive.

    ``--rename-globals false`` is the load-bearing one: Python pushes
    ``appendLog(...)`` / ``updateStats(...)`` into the document by name.
    """
    return [
        "--compact", "true",
        "--control-flow-flattening", "true",
        "--control-flow-flattening-threshold", "0.75",
        "--string-array", "true",
        "--string-array-encoding", "rc4",
        "--string-array-threshold", "0.75",
        "--string-array-rotate", "true",
        "--string-array-shuffle", "true",
        "--split-strings", "true",
        "--split-strings-chunk-length", "8",
        "--self-defending", "true",
        "--disable-console-output", "true",
        "--dead-code-injection", "true",
        "--dead-code-injection-threshold", "0.25",
        "--identifier-names-generator", "hexadecimal",
        "--rename-globals", "false",
        "--rename-properties", "false",
        "--unicode-escape-sequence", "false",
    ]


def _node_check(path: Path, node: Optional[str]) -> Tuple[bool, str]:
    if not node:
        return True, "node not available"
    completed = subprocess.run(
        [node, "--check", str(path)],
        text=True,
        capture_output=True,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    return completed.returncode == 0, (completed.stderr or "").strip()[:600]


def _missing_bridge_globals(path: Path) -> List[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # pragma: no cover
        return list(BRIDGE_GLOBALS)
    return [name for name in BRIDGE_GLOBALS if name not in text]


def harden_frontend(*, strict: bool = True) -> None:
    """Obfuscate ``build_protected/ui/*.js`` + strip CSS/HTML comments.

    Runs after the in-tree protection pass (which already minified the file)
    and before PyInstaller copies ``ui/`` into the bundle.  In a **production**
    build (``strict``) every script must be obfuscated by
    ``javascript-obfuscator``: a missing node/npx, a failed obfuscation, a
    syntax error or a renamed bridge global fails the build instead of
    silently shipping the readable in-tree minifier.  ``--allow-js-fallback``
    is the debug escape (never publish).
    """
    ui = PROTECTED / "ui"
    node = _which("node", "node.exe")
    npx = _which("npx", "npx.cmd")
    scripts = sorted(ui.glob("*.js"))
    obfuscated: List[str] = []

    if not scripts:
        _fail("build_protected/ui has no JavaScript to protect")

    if not (npx and node):
        if strict:
            _fail(
                "node/npx is required for javascript-obfuscator - install Node.js "
                "or pass --allow-js-fallback for a debug build (never publish it)"
            )
        _log("npx/node unavailable - keeping the minified JavaScript (debug build)")
        _STATE["javascript"] = "in-tree minifier (node/npx unavailable, debug)"
        _strip_markup_comments(ui)
        return

    for script in scripts:
        backup = BUILD / "js_backup" / script.name
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(script, backup)
        output = BUILD / "js_out" / script.name
        output.parent.mkdir(parents=True, exist_ok=True)
        command = [
            npx, "--yes", JS_OBFUSCATOR,
            str(script),
            "--output", str(output),
        ] + _obfuscator_options()
        try:
            _run(command, timeout=900)
        except (RuntimeError, subprocess.SubprocessError) as exc:
            if strict:
                _fail(f"javascript-obfuscator failed for {script.name}: {exc}")
            _log(f"!! javascript-obfuscator failed for {script.name}: {exc}")
            shutil.copy2(backup, script)
            continue
        ok, detail = _node_check(output, node)
        if not ok:
            if strict:
                _fail(f"obfuscated {script.name} is not valid JavaScript: {detail}")
            _log(f"!! obfuscated {script.name} is not valid JavaScript - keeping "
                 f"the minified version ({detail})")
            continue
        shutil.copy2(output, script)
        missing = _missing_bridge_globals(script)
        if missing:
            message = (
                "obfuscation renamed the bridge entry point(s) "
                + ", ".join(missing)
            )
            if strict:
                _fail(f"{message} in {script.name}")
            _log(f"!! {message} - restoring the minified {script.name}")
            shutil.copy2(backup, script)
            continue
        obfuscated.append(script.name)

    if strict and len(obfuscated) != len(scripts):
        _fail(
            "javascript-obfuscator did not protect every UI script "
            f"({len(obfuscated)}/{len(scripts)})"
        )

    _STATE["javascript"] = (
        "javascript-obfuscator (" + ", ".join(obfuscated) + ")"
        if obfuscated
        else "in-tree minifier (node/npx unavailable or refused)"
    )

    _strip_markup_comments(ui)


def _strip_markup_comments(ui: Path) -> None:
    """CSS / HTML: comments only (no whitespace collapse that changes layout)."""
    for name, cleaner in (
        ("style.css", _strip_css_comments),
        ("index.html", _strip_html_comments),
    ):
        target = ui / name
        if not target.is_file():
            continue
        before = target.stat().st_size
        target.write_text(cleaner(target.read_text(encoding="utf-8")), encoding="utf-8")
        _log(f"{name}: {before} -> {target.stat().st_size} bytes")


def validate_frontend() -> None:
    """Every bridge global must still be reachable from the shipped markup."""
    app_js = PROTECTED / "ui" / "app.js"
    if not app_js.is_file():
        _fail("build_protected/ui/app.js is missing")
    missing = _missing_bridge_globals(app_js)
    if missing:
        _fail("the UI lost bridge entry point(s): " + ", ".join(missing))
    index = PROTECTED / "ui" / "index.html"
    text = index.read_text(encoding="utf-8", errors="replace").lower()
    for hook in ("app.js", "style.css"):
        if hook not in text:
            _fail(f"ui/index.html no longer references {hook}")
    # The bridge itself lives in app.js (index.html only loads it): without this
    # call no push from Python ever reaches the page.
    if "pywebview" not in app_js.read_text(encoding="utf-8", errors="replace").lower():
        _fail("ui/app.js no longer talks to window.pywebview - the bridge is dead")


# ---------------------------------------------------------------------------
# 4. Native compilation + 5. PyInstaller
# ---------------------------------------------------------------------------
def compile_native(protector: Any, *, skip_native: bool) -> None:
    report = bp.native_compile(protector, force_bytecode=skip_native)
    _STATE["native"] = list(report["native"])
    _STATE["bytecode"] = list(report["bytecode"])
    if skip_native:
        bp.bytecode_pass(protector)
        return
    if report["bytecode"]:
        # A production build must never fall back to readable bytecode for a
        # unit Nuitka could not finish.  Failing here is the whole point of the
        # native stage; --skip-native is the explicit debug escape.
        _fail(
            "Nuitka did not compile "
            + ", ".join(report["bytecode"])
            + " - refusing to ship a bytecode fallback (fix the unit, or pass "
            "--skip-native with ORDERCART_ALLOW_SKIP_NATIVE=1 for a debug build)"
        )
    if not report["native"]:
        _fail("no module was compiled natively - the release would ship readable bytecode")


def package(protector: Any, *, skip_native: bool) -> None:
    bp.STAGE = STAGE
    bp.WORK = WORK
    bp.SPEC = ROOT / "OrderCart_protected.spec"
    bp.write_import_manifest(protector)
    bp.pyinstaller_build()


# ---------------------------------------------------------------------------
# 6. Assembly
# ---------------------------------------------------------------------------
def _copy_if_present(source: Path, target: Path) -> bool:
    if not source.is_file():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return True


def bundle_vc_runtime(release: Path) -> List[str]:
    """Make sure the VC++ runtime DLLs travel with the app."""
    internal = release / "_internal"
    internal.mkdir(parents=True, exist_ok=True)
    existing = {path.name.lower() for path in internal.iterdir() if path.is_file()}

    search_dirs: List[Path] = [
        Path(sys.base_prefix),
        Path(sys.base_prefix) / "DLLs",
        Path(sys.base_prefix) / "Library" / "bin",
        Path(sys.base_prefix) / "Library" / "mingw-w64" / "bin",
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32",
    ]
    copied: List[str] = []
    missing: List[str] = []
    for name in VC_RUNTIME_DLLS:
        if name.lower() in existing:
            continue
        for folder in search_dirs:
            candidate = folder / name
            if candidate.is_file():
                shutil.copy2(candidate, internal / name)
                copied.append(name)
                break
        else:
            missing.append(name)
    if copied:
        _log(f"VC++ runtime copied: {', '.join(copied)}")
    if missing:
        _log(f"VC++ runtime not found on this build machine: {', '.join(missing)}")
    return copied


def write_readme(release: Path, version: str) -> None:
    """The three steps a customer needs, in plain text."""
    text = f"""OrderCart v{version} - portable Windows build
{'=' * (len('OrderCart v' + version + ' - portable Windows build'))}

HOW TO START
------------
1. Extract the WHOLE 'OrderCart' folder from the ZIP (right-click the ZIP ->
   'Extract All...').  Do not run OrderCart.exe from inside the ZIP viewer.
2. Open the extracted OrderCart folder and double-click OrderCart.exe.
   Windows may show 'Windows protected your PC' - click 'More info' ->
   'Run anyway' (the app is not code-signed).
3. Keep OrderCart.exe inside its folder.  Do not move it to the Desktop or
   into another folder: the program needs the _internal folder next to it.

FIRST START
-----------
* Windows 10/11 needs the Microsoft Edge WebView2 Runtime.  Windows 11 and
  up-to-date Windows 10 already have it.  If it is missing, OrderCart offers to
  install it and opens Microsoft's official installer.
* Everything OrderCart writes lives in the 'data' folder inside this one -
  settings, the resume database, downloaded screenshots, logs and exports.  To
  move your setup to another PC, copy the whole folder (including 'data').
* If the folder is read-only (for example when it sits in Program Files),
  OrderCart stores its data in %LOCALAPPDATA%\\OrderCart instead and says so in
  the log.

ACTIVATION
----------
The first window asks for your licence key.  Send the short PC-ID shown in the
window to the seller to receive a key for this PC.  A key works on one PC.

TROUBLESHOOTING
---------------
* Nothing happens on start: install the WebView2 runtime (linked above).
* 'Missing DLL': extract the ZIP again - a partial extraction is the usual
  cause.
* Logs are in 'data\\logs\\ordercart.log'.  Send that file with any support
  request.

OrderCart is a WhatsApp order-collection tool.  It is not affiliated with
WhatsApp, Meta or Meesho.
"""
    (release / "README.txt").write_text(text, encoding="utf-8", newline="\r\n")


def _critical_entries(release: Path) -> List[str]:
    """Relative paths of the security units the manifest must protect."""
    entries: List[str] = []
    for path in sorted(release.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(release).as_posix()
        stem = path.name.split(".")[0]
        if stem in CRITICAL_PREFIXES or any(
            part in CRITICAL_PREFIXES for part in relative.split("/")
        ):
            entries.append(relative)
    return entries


def _load_asset_signing_key():
    """The seller's RSA private key for the asset manifest (hard fail when absent).

    Same key as the release-update signature: one offline key, two jobs.
    """
    import importlib

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    rsa = importlib.import_module("msguard.rsa")
    for candidate in (
        ROOT / "admin_keymaker" / "private.pem",
        ROOT / "msguard_keys" / "private.pem",
    ):
        if candidate.is_file():
            try:
                return rsa.load_private_key(candidate.read_text(encoding="utf-8"))
            except Exception as exc:
                _fail(f"cannot read the signing key {candidate}: {exc}")
    _fail(
        "no signing key found for asset_manifest.json - expected "
        "admin_keymaker/private.pem or msguard_keys/private.pem"
    )


def key_sign_bytes(key: Any, data: bytes) -> str:
    """Base64 RSA-SHA256 signature over ``data`` (matches ``msguard.rsa``).

    ``msguard.rsa`` signs through the module-level ``rsa.sign(key, message)``:
    ``PrivateKey`` is a plain data holder with no ``sign`` method.
    """
    import base64

    from msguard import rsa

    return base64.b64encode(rsa.sign(key, data)).decode("ascii")


def _write_manifest_copies(release: Path, manifest: Dict[str, Any]) -> Path:
    """Write the manifest at the app root *and* inside ``_internal/``.

    2.2.0-era updaters replaced only ``OrderCart.exe`` and ``_internal/``.  The
    second copy means an upgraded install still finds a valid manifest when the
    root one was left behind.  Paths inside it stay app-root relative.

    Layer 4: each copy is then **signed** with the seller's offline RSA key
    (``msguard/rsa.py``); ``integrity.preflight`` verifies the signature
    before it trusts a single hash in the manifest.  A missing key is a hard
    build failure: an unsigned manifest is refused by every shipped build.
    """
    path = Path(integrity.write_manifest(str(release), manifest))
    internal_dir = release / "_internal"
    internal_dir.mkdir(exist_ok=True)
    shutil.copy2(path, internal_dir / integrity.MANIFEST_NAME)

    key = _load_asset_signing_key()
    for target in (path, internal_dir / integrity.MANIFEST_NAME):
        signature = key_sign_bytes(key, target.read_bytes())
        sig_path = target.with_name(target.name + ".sig")
        sig_path.write_text(signature + "\n", encoding="ascii")
    return path


def assemble(protector: Any, version: str) -> None:
    bundle = STAGE / APP_NAME
    if not (bundle / f"{APP_NAME}.exe").is_file():
        _fail(f"PyInstaller produced no {APP_NAME}.exe in {bundle}")

    if RELEASE.exists():
        try:
            shutil.rmtree(RELEASE)
        except PermissionError as exc:
            _fail(
                f"{RELEASE} is locked - close OrderCart.exe (and Explorer) and retry ({exc})"
            )
    DIST.mkdir(parents=True, exist_ok=True)
    shutil.copytree(bundle, RELEASE)

    for name in (
        "OrderCart.exe.config",
        "app.ico",
        "VERSION",
        "build_info.json",
        "config.example.yaml",
    ):
        _copy_if_present(ROOT / name, RELEASE / name)

    write_readme(RELEASE, version)
    _STATE["vc_runtime"] = bundle_vc_runtime(RELEASE)

    # Developer leftovers can only come from a stray copy step.
    bp.RELEASE = RELEASE
    bp._purge_dev_artefacts()

    # The guard / licence units are hashed **and** marked critical: a patched
    # licence module must stop the app, a patched picture must not (see
    # integrity.py).
    critical = _critical_entries(RELEASE)
    manifest = integrity.build_manifest(
        str(RELEASE),
        version=version,
        critical=critical,
        # A PyInstaller onedir bundle keeps ``ui/`` inside ``_internal/``; the
        # runtime resolves it through sys._MEIPASS.  Both layouts are pinned so
        # a future packaging change cannot silently stop the check.
        patterns=("ui", "_internal/ui"),
        also=(
            "README.txt",
            "VERSION",
            "build_info.json",
            "config.example.yaml",
            "OrderCart.exe.config",
        )
        + tuple(critical),
        built=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    path = _write_manifest_copies(RELEASE, manifest)
    _log(f"asset manifest: {len(manifest['files'])} files "
         f"({len(manifest['critical'])} critical) -> {Path(path).relative_to(ROOT)} "
         f"+ {(RELEASE / '_internal' / integrity.MANIFEST_NAME).relative_to(ROOT)}")


# ---------------------------------------------------------------------------
# 7. Audit
# ---------------------------------------------------------------------------
#: Text files a developer path or a secret could hide in.
_TEXT_SUFFIXES = {".txt", ".json", ".js", ".html", ".css", ".config", ".yaml", ".yml"}
_DEV_PATH_MARKERS = ("c:\\users\\", "c:/users/", "/home/", "\\downloads\\")


def _scan_text(release: Path, *, limit: int = 4 * 1024 * 1024) -> List[str]:
    """Look for a developer path inside the shipped text files.

    Only the app's own text assets are read: the dependency tree inside
    ``_internal/`` (OpenCV sources, neonize protobuf stubs, licence texts) is
    third-party data, and scanning it costs minutes for no signal.  The one
    exception is ``_internal/ui``, which is our own front end.
    """
    problems: List[str] = []
    for path in release.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in _TEXT_SUFFIXES:
            continue
        relative = path.relative_to(release).as_posix()
        if relative.startswith("_internal/") and not relative.startswith("_internal/ui/"):
            continue
        try:
            if path.stat().st_size > limit:
                continue
            text = path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        for marker in _DEV_PATH_MARKERS:
            if marker in text:
                problems.append(f"developer path {marker!r} in {relative}")
                break
    return problems


def _key_material(release: Path, first_party: Iterable[str]) -> List[str]:
    """Key material that belongs to us - a dependency's CA bundle is not one."""
    owned = set(first_party)
    problems: List[str] = []
    for pattern in ("*.pem", "*.pfx", "*.key"):
        for path in release.rglob(pattern):
            parts = path.relative_to(release).parts
            # ``_internal/certifi/cacert.pem`` is data a library ships.  A file
            # of *ours* - next to the exe or inside one of our packages - is a
            # leak: the signing key must never leave the seller's machine.
            if (
                len(parts) > 1
                and parts[0] == "_internal"
                and parts[1].split(".")[0] not in owned
            ):
                continue
            problems.append(f"key material in the package: {Path(*parts)}")
    return problems


def _runtime_artifact(relative: Path) -> bool:
    """True for state a build must never ship (DBs, WAL sidecars, guard.bin).

    ``data/`` is created on the customer's first run; a ``*.db`` or a
    ``state/guard.bin`` in the payload is a developer machine's credential or
    order history leaking into the download.
    """
    lowered = relative.name.lower()
    parts = {part.lower() for part in relative.parts}
    if lowered == "guard.bin":
        return True
    if "state" in parts:
        return True
    for suffix in (
        ".db", ".db-wal", ".db-shm",
        ".sqlite", ".sqlite-wal", ".sqlite-shm",
        ".sqlite3", ".sqlite3-wal", ".sqlite3-shm",
    ):
        if lowered.endswith(suffix):
            return True
    # SQLite sidecars are always "<db>-wal" / "<db>-shm"; reject the shape even
    # when the main database used an unusual extension.
    return lowered.endswith("-wal") or lowered.endswith("-shm")


def audit(protector: Any, *, allow_bytecode: bool) -> List[str]:
    """Everything that must never reach a customer raises a problem."""
    problems: List[str] = []
    first_party = bp._first_party_names(protector)

    for path in RELEASE.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(RELEASE)
        name = path.name
        parts = relative.parts

        if name.endswith(".py") and bp._is_first_party(relative, first_party):
            problems.append(f"Python source in the package: {relative}")
        elif ".pyc" in name and not allow_bytecode and bp._is_first_party(
            relative, first_party
        ):
            problems.append(f"application bytecode in the package: {relative}")
        elif name in {"config.yaml", ".env", "private.pem", "keys.local.json",
                      "licenses.json", "clients.json", "git.json",
                      "config.dat"}:
            # Task 3.2: the KeyMaker's client list, its Gist config and the
            # DPAPI secret blob are seller-side secrets - never ship them.
            problems.append(f"developer secret in the package: {relative}")
        elif any(
            part in {".git", "tests", ".pytest_cache", "__pycache__",
                     "admin_keymaker", "keymaker", "msguard_keys",
                     "build_protected", "ui-mockups"}
            for part in parts
        ):
            problems.append(f"developer folder in the package: {relative}")
        elif _runtime_artifact(relative):
            problems.append(f"runtime state in the package: {relative}")

    problems.extend(_key_material(RELEASE, first_party))

    for required in (
        f"{APP_NAME}.exe",
        "OrderCart.exe.config",
        "_internal",
        "config.example.yaml",
        "README.txt",
        integrity.MANIFEST_NAME,
        integrity.INTERNAL_MANIFEST_NAME,
        "VERSION",
    ):
        if not (RELEASE / required).exists():
            problems.append(f"missing from the package: {required}")

    # The release updater and the licence core are first-party native units.
    suffix = ".pyc" if allow_bytecode else ".pyd"
    for unit in ("updater", "client_guard", "licence", "msguard", "integrity",
                 "main_web"):
        if not any(RELEASE.rglob(f"{unit}*{suffix}")):
            problems.append(f"missing native unit {unit}*{suffix}")

    # Every first-party module must be a native unit in a production build.  A
    # partially failed Nuitka run used to fall back to bytecode silently.
    if not allow_bytecode:
        for unit in sorted(first_party):
            if not any(RELEASE.rglob(f"{unit}*.pyd")):
                problems.append(f"first-party module is not native: {unit}*.pyd")

    # The base VC++ runtime is the one a clean Windows install can genuinely
    # lack; the sibling DLLs are best-effort (they are often absent even on a
    # healthy build machine) and were reported by bundle_vc_runtime().
    internal = RELEASE / "_internal"
    if internal.is_dir():
        names = {
            path.name.lower() for path in internal.iterdir() if path.is_file()
        }
        if "vcruntime140.dll" not in names:
            problems.append("missing VC++ runtime DLL: vcruntime140.dll")

    if (RELEASE / "data").exists():
        problems.append("a data/ folder was shipped - it must be created on first run")

    # Task 3.2: the shipped UI must carry the obfuscator's markers.  A
    # fallback build whose ``app.js`` is only minified (readable identifiers,
    # every bridge call visible) must never pass verification.
    app_js = RELEASE / "_internal" / "ui" / "app.js"
    if app_js.is_file():
        try:
            js_text = app_js.read_text(encoding="utf-8", errors="replace")
        except OSError:
            js_text = ""
        if js_text and "pywebview" in js_text and "internal_id" in js_text \
                and "_0x" not in js_text:
            problems.append(
                "ui/app.js is not obfuscated (no _0x markers - a minified "
                "fallback build must never ship)"
            )
    else:
        problems.append("missing from the package: _internal/ui/app.js")

    problems.extend(_scan_text(RELEASE))
    return problems


# ---------------------------------------------------------------------------
# 8. Archive
# ---------------------------------------------------------------------------
def archive_name(version: str) -> str:
    return f"{APP_NAME}_v{version}_Win64.zip"


def legacy_archive_name(version: str) -> str:
    return f"{APP_NAME}_Portable_v{version}.zip"


def _write_zip(target: Path, root: str) -> None:
    """Max-deflate ``target`` with every file of the release under ``root``."""
    if target.exists():
        target.unlink()
    with zipfile.ZipFile(
        target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as handle:
        for path in sorted(RELEASE.rglob("*")):
            if path.is_file():
                handle.write(path, Path(root) / path.relative_to(RELEASE))
    _log(f"archive: dist/{target.name} ({_mb(target)})")


def write_checksums(archives: Iterable[Path]) -> Path:
    """Write ``dist/SHA256SUMS.txt``: one line per archive (+ the inner exe)."""
    sums = DIST / "SHA256SUMS.txt"
    exe = RELEASE / f"{APP_NAME}.exe"
    lines = [f"{_sha256(path)}  {path.name}" for path in archives]
    if exe.is_file():
        lines.append(f"{_sha256(exe)}  {APP_NAME}/{APP_NAME}.exe")
    sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _log(f"checksums: dist/{sums.name} ({len(lines)} entries)")
    return sums


def write_archive(version: str, *, legacy: bool = True) -> Tuple[Path, Path]:
    """Write the ZIP(s) and ``SHA256SUMS.txt``.

    The shipped archive is ``OrderCart_v<version>_Win64.zip`` with one
    ``OrderCart/`` root.  The same payload is also written as
    ``OrderCart_Portable_v<version>.zip`` under the old ``OrderCart_Portable/``
    root: installs older than 2.3.0 look for that exact asset name, so without
    it they can see a new release but never download it ("The release has no
    OrderCart_Portable_v*.zip asset.").
    """
    DIST.mkdir(parents=True, exist_ok=True)
    archives: List[Path] = []
    target = DIST / archive_name(version)
    _write_zip(target, APP_NAME)
    archives.append(target)
    if legacy:
        archives.append(write_legacy_archive(version))
    return target, write_checksums(archives)


def write_legacy_archive(version: str) -> Path:
    """Write ``OrderCart_Portable_v<version>.zip`` (legacy root, same payload)."""
    compat = DIST / legacy_archive_name(version)
    _write_zip(compat, LEGACY_ROOT)
    return compat


# ---------------------------------------------------------------------------
# 9. Verification (extract the customer ZIP and prove it starts)
# ---------------------------------------------------------------------------
def _extract(zip_path: Path, destination: Path) -> Path:
    if destination.exists():
        shutil.rmtree(destination, ignore_errors=True)
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(destination)
    roots = {item.name for item in destination.iterdir()}
    if roots != {APP_NAME}:
        _fail(f"the archive must contain one {APP_NAME}/ folder, found {sorted(roots)}")
    return destination / APP_NAME


def _gui_smoke(exe: Path, seconds: int = 60) -> Tuple[bool, str]:
    """Open the real window and wait until the app says it started."""
    log_file = exe.parent / "data" / "logs" / "ordercart.log"
    try:
        process = subprocess.Popen(
            [str(exe)],
            cwd=str(exe.parent),
            close_fds=True,
        )
    except OSError as exc:
        return False, f"could not launch the window: {exc}"

    marker = "OrderCart web started"
    deadline = time.time() + seconds
    try:
        while time.time() < deadline:
            if process.poll() is not None:
                return False, f"the window closed immediately (exit {process.returncode})"
            try:
                if log_file.is_file() and marker in log_file.read_text(
                    encoding="utf-8", errors="replace"
                ):
                    return True, "the window opened and logged its start"
            except OSError:
                pass
            time.sleep(1.5)
        return False, f"the window did not reach {marker!r} within {seconds}s"
    finally:
        try:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=20)
        except Exception:  # pragma: no cover - best effort
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=20,
                    creationflags=0x08000000,
                )
            except Exception:
                pass


def verify(zip_path: Path, *, gui: bool, protector: Any) -> Dict[str, Any]:
    """Extract to ``build/verify_extract/`` and run the shipped self-test."""
    app = _extract(zip_path, VERIFY)
    exe = app / f"{APP_NAME}.exe"
    result: Dict[str, Any] = {"folder": str(app), "checks": []}
    first_party = bp._first_party_names(protector)

    def check(name: str, ok: bool, detail: str = "") -> None:
        result["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        _log(f"  [{'ok' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")

    check("the archive carries OrderCart.exe", exe.is_file())
    # Dependency code may ship as .py (OpenCV's loader does, by design); only
    # *our* modules are a leak.
    leaked_source = [
        path.relative_to(app).as_posix()
        for path in app.rglob("*.py")
        if bp._is_first_party(path.relative_to(app), first_party)
    ]
    check(
        "no application source inside the archive",
        not leaked_source,
        ", ".join(leaked_source[:3]),
    )
    root_manifest = integrity.read_manifest_file(
        str(app / integrity.MANIFEST_NAME)
    )
    internal_manifest = integrity.read_manifest_file(
        str(app / "_internal" / integrity.MANIFEST_NAME)
    )
    check(
        "the archive carries asset_manifest.json at the root and in _internal",
        root_manifest is not None and internal_manifest is not None,
    )
    if root_manifest is not None and internal_manifest is not None:
        check("both asset manifests are identical", root_manifest == internal_manifest)
        for label, manifest in (
            ("root", root_manifest),
            ("_internal fallback", internal_manifest),
        ):
            missing_critical = integrity.missing_critical(manifest)
            check(
                f"the {label} asset manifest pins every security unit",
                not missing_critical,
                ", ".join(missing_critical),
            )
            mismatches, critical, _checked = integrity.verify_manifest(
                manifest, str(app)
            )
            check(
                f"the extracted copy matches the {label} asset manifest",
                not mismatches,
                ", ".join((mismatches or critical)[:3]),
            )
    check(
        "the developer folder is not in the archive",
        not (VERIFY / APP_NAME / "tests").exists()
        and not (VERIFY / APP_NAME / ".git").exists(),
    )
    leaked = _scan_text(app)
    check("no developer path inside the archive", not leaked,
          "; ".join(leaked[:3]) if leaked else "")

    # The shipped exe must run the real start-up path from a clean extraction.
    report_path = VERIFY / "selftest.json"
    try:
        completed = subprocess.run(
            [str(exe), f"--self-test={report_path}"],
            cwd=str(app),
            text=True,
            capture_output=True,
            timeout=300,
            creationflags=0x08000000,
        )
        exit_code = completed.returncode
    except (OSError, subprocess.SubprocessError) as exc:
        exit_code = -1
        _log(f"  !! could not run the self-test: {exc}")

    payload: Dict[str, Any] = {}
    if report_path.is_file():
        try:
            payload = json.loads(report_path.read_text(encoding="utf-8"))
        except ValueError:
            payload = {}
    failing = [
        entry.get("name")
        for entry in payload.get("checks", [])
        if entry.get("required", True) and not entry.get("ok")
    ]
    check(
        "OrderCart.exe --self-test passes from the extracted folder",
        exit_code == 0 and bool(payload.get("ok")),
        "exit %s%s" % (exit_code, f", failed: {', '.join(failing)}" if failing else ""),
    )
    data_dir = app / "data"
    check(
        "the data/ folder initialises next to the exe",
        data_dir.is_dir() and (data_dir / "logs").is_dir(),
        str(data_dir),
    )
    check(
        "the settings file was created in data/",
        (data_dir / "config.yaml").exists() or (data_dir / "state").is_dir(),
    )

    if gui:
        ok, detail = _gui_smoke(exe)
        check("the window opens from the extracted folder", ok, detail)

    result["ok"] = all(item["ok"] for item in result["checks"])
    return result


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def write_report(zip_path: Optional[Path], verification: Optional[Dict[str, Any]]) -> None:
    payload = {
        "app": APP_NAME,
        "version": _STATE["version"],
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seconds": round(time.time() - _STARTED, 1),
        "python": sys.version.split()[0],
        "javascript": _STATE["javascript"],
        "native_modules": _STATE["native"],
        "bytecode_modules": _STATE["bytecode"],
        "vc_runtime_copied": _STATE["vc_runtime"],
        "problems": _STATE["problems"],
        "archive": str(zip_path.name) if zip_path else "",
        "archive_sha256": _sha256(zip_path) if zip_path and zip_path.is_file() else "",
        "verification": verification or {},
    }
    try:
        _ensure_build_dir()
        REPORT_PATH.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    except OSError:  # pragma: no cover
        pass


def _summary(version: str, zip_path: Optional[Path], problems: List[str]) -> None:
    _log("\n================ RELEASE SUMMARY ================")
    _log(f"version        : {version}")
    _log(f"native modules : {len(_STATE['native'])} ({', '.join(_STATE['native'][:6])}"
         f"{'...' if len(_STATE['native']) > 6 else ''})")
    if _STATE["bytecode"]:
        _log(f"bytecode units : {len(_STATE['bytecode'])} "
             f"({', '.join(_STATE['bytecode'])})")
    _log(f"javascript     : {_STATE['javascript']}")
    if _STATE["vc_runtime"]:
        _log(f"vc++ runtime   : {', '.join(_STATE['vc_runtime'])}")
    _log(f"release folder : {RELEASE.relative_to(ROOT)}")
    if zip_path:
        _log(f"archive        : dist/{zip_path.name} ({_mb(zip_path)})")
        _log(f"sha256         : {_sha256(zip_path)}")
    _log(f"report         : {REPORT_PATH.relative_to(ROOT)}")
    if problems:
        _log("\nPROBLEMS:")
        for problem in problems:
            _log(f"  !! {problem}")
    _log(f"finished in {time.time() - _STARTED:.0f}s")
    _log("=================================================")


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the protected, portable OrderCart release."
    )
    parser.add_argument("--skip-native", action="store_true",
                        help="debug only: ship obfuscated .pyc instead of .pyd "
                             "(requires ORDERCART_ALLOW_SKIP_NATIVE=1)")
    parser.add_argument("--allow-js-fallback", action="store_true",
                        help="debug only: keep the in-tree minifier when "
                             "javascript-obfuscator is unavailable/fails")
    parser.add_argument("--no-zip", action="store_true",
                        help="stop after the audit (no archive/verification)")
    parser.add_argument("--no-legacy-zip", action="store_true",
                        help="skip the OrderCart_Portable_v*.zip compatibility "
                             "archive that installs older than 2.3.0 need")
    parser.add_argument("--keep-stage", action="store_true",
                        help="keep build/release/ for inspection")
    parser.add_argument("--stage-only", action="store_true",
                        help="stop after PyInstaller")
    parser.add_argument("--no-gui-verify", action="store_true",
                        help="never open the window during verification")
    parser.add_argument("--gui-verify", action="store_true",
                        help="open the window even if OrderCart is already running")
    parser.add_argument("--version", default="",
                        help="override updater.APP_VERSION (X.Y.Z)")
    args = parser.parse_args(argv)

    _ensure_build_dir()
    try:
        LOG_PATH.unlink()
    except OSError:
        pass

    version = _app_version(args.version)
    _STATE["version"] = version
    _log(f"OrderCart release build v{version}")

    if args.skip_native and os.environ.get(
        "ORDERCART_ALLOW_SKIP_NATIVE", ""
    ).strip().lower() not in {"1", "true", "yes", "on"}:
        _fail(
            "--skip-native is a debug switch: a customer build must ship Nuitka "
            ".pyd units.  Set ORDERCART_ALLOW_SKIP_NATIVE=1 only for a local "
            "debug build, and never publish it."
        )
    if args.allow_js_fallback:
        _log("!! --allow-js-fallback: the UI may ship without full obfuscation "
             "(debug build, never publish)")

    total = 9
    _step(1, total, "Preflight")
    preflight(need_native=not args.skip_native)
    if not args.keep_stage:
        shutil.rmtree(STAGE, ignore_errors=True)
        shutil.rmtree(WORK, ignore_errors=True)

    _step(2, total, "Protection pass (docstrings, strings, UI minification)")
    bp.sync_version_file()
    protector = protection_pass()

    _step(3, total, "Front-end hardening (javascript-obfuscator, CSS/HTML)")
    harden_frontend(strict=not args.allow_js_fallback)
    validate_frontend()

    _step(4, total, "Native compilation (Nuitka -> machine code)")
    compile_native(protector, skip_native=args.skip_native)

    _step(5, total, "Hidden imports + PyInstaller --onedir bundle")
    package(protector, skip_native=args.skip_native)
    if args.stage_only:
        _log(f"stage kept at {STAGE}")
        return 0

    _step(6, total, "Release assembly (support files, VC++ runtime, manifest)")
    assemble(protector, version)

    _step(7, total, "Audit (no source, bytecode, secrets or dev paths)")
    problems = audit(protector, allow_bytecode=args.skip_native)
    _STATE["problems"] = problems
    if problems:
        for problem in problems:
            _log(f"  !! {problem}")
        _fail(f"{len(problems)} audit problem(s) - nothing was published")

    zip_path: Optional[Path] = None
    verification: Dict[str, Any] = {}
    if args.no_zip:
        _log("--no-zip: skipping the archive and the verification pass")
    else:
        _step(8, total, "Archive (max deflate) + SHA256SUMS")
        zip_path, _sums = write_archive(version, legacy=not args.no_legacy_zip)

        _step(9, total, "Verification (extract the ZIP, self-test, window)")
        gui = not args.no_gui_verify
        if gui and not args.gui_verify and _ordercart_running():
            gui = False
            _log("a running OrderCart.exe holds the WhatsApp session - skipping the "
                 "window smoke test (close it and rebuild with --gui-verify)")
        verification = verify(zip_path, gui=gui, protector=protector)
        if not verification.get("ok"):
            _fail("the extracted release failed verification")

    _summary(version, zip_path, problems)
    write_report(zip_path, verification)

    if not args.keep_stage:
        shutil.rmtree(STAGE, ignore_errors=True)
        shutil.rmtree(WORK, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
