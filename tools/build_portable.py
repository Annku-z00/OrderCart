"""Build the protected, portable OrderCart release.

One command produces the customer package::

    py -3.12 tools/build_portable.py

What it does, in order
----------------------
1. **Version** - read ``updater.APP_VERSION`` (the single source of truth)
   and mirror it into ``VERSION`` before ``make_build_info.py`` stamps the
   commit.  A release whose two values disagree cannot be built.
2. **Protection pass** - ``tools/obfuscate_code.py`` writes ``build_protected/``:
   docstrings, comments and debug logging removed, sensitive literals
   (Google Lens endpoint, regexes, ledger URLs) encrypted with a random
   per-build keystream, UI JavaScript minified.
3. **Native pass** - every first-party module is compiled to x86-64 machine
   code with Nuitka.  Each package (``core``, ``ocr`` …) becomes **one** ``.pyd``
   that also carries its submodules, and each top-level module (``main_web``,
   ``updater`` …) becomes its own.  No ``.py`` or ``.pyc`` of the application
   survives.  If a unit cannot be compiled the driver falls back to bytecode
   for that unit only and says so loudly.
4. **PyInstaller** - ``OrderCart_protected.spec`` packages the native tree into
   a ``--onedir --windowed`` bundle, using a generated hidden-import manifest
   (PyInstaller cannot see the imports inside a ``.pyd``).
5. **Assembly** - the bundle is copied to ``dist/OrderCart_Portable/`` with the
   support files a portable copy needs, and every developer artefact
   (``config.yaml``, ``logs/``, ``state/``, ``assets/``, ``exports/``, ``.git``,
   ``tests/``, ``__pycache__``) is refused.
6. **Zip + checksums** - ``dist/OrderCart_Portable_v<APP_VERSION>.zip`` (one
   top-level ``OrderCart_Portable/`` folder inside) plus
   ``dist/SHA256SUMS.txt`` in the standard ``<sha256>  <filename>`` form, the
   exact pair the in-app GitHub Releases updater downloads and verifies.

The result resolves every writable path against ``Path(sys.executable).parent``
(``main_web._app_root``), so the folder can be moved to another disk or a USB
stick and keeps its ``config.yaml``, ``state/``, ``assets/`` and ``exports/``.

Exit code is non-zero when the audit finds a leak, so a release can be gated on
this script in CI.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import time
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
PROTECTED = ROOT / "build_protected"
ENTRY_DIR = ROOT / "build_protected_entry"
SPEC = ROOT / "OrderCart_protected.spec"
STAGE = ROOT / "build" / "portable_stage"
WORK = ROOT / "build" / "pyinstaller_work"
RELEASE = ROOT / "dist" / "OrderCart_Portable"
APP_NAME = "OrderCart"


def _load_app_version() -> str:
    """Read ``APP_VERSION`` from ``updater.py`` without importing into sys.path.

    ``updater`` is the one source of truth for the shipped release version.
    The driver mirrors it into ``VERSION`` and names the release ZIP from it,
    so the build, the UI and the update check can never disagree.

    ``updater`` imports ``msguard`` at module level (the signed-update
    verification), so the repo root must be on ``sys.path`` before it is
    executed - otherwise a standalone load dies with ``ModuleNotFoundError``.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    path = ROOT / "updater.py"
    spec = importlib.util.spec_from_file_location("ordercart_release_version", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise SystemExit(f"cannot read {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    value = str(getattr(module, "APP_VERSION", "") or "").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", value):
        raise SystemExit(f"updater.APP_VERSION is not SemVer: {value!r}")
    return value


APP_VERSION = _load_app_version()
ARCHIVE = ROOT / "dist" / f"OrderCart_Portable_v{APP_VERSION}.zip"
CHECKSUMS = ROOT / "dist" / "SHA256SUMS.txt"

#: Modules a ``--onedir`` bundle must keep out of the customer copy.
DEV_ARTEFACTS = (
    "config.yaml",
    ".git",
    "tests",
    "__pycache__",
    ".env",
    ".pytest_cache",
    ".vscode",
)

#: Runtime-only imports that no static scan can see: pywebview picks its
#: backend at import time, pythonnet loads ``clr_loader`` dynamically, and
#: ``tkinter`` is imported lazily by the clipboard fallback.
#: PyWinRT projection namespaces used by the local-first OCR fast path.
#: Nuitka does not inherit PyInstaller's PyWinRT hook, so the OCR unit names
#: every projection explicitly and includes the ``_table.pywinrt`` data files.
WINRT_PACKAGES = (
    "winrt",
    "winrt.runtime",
    "winrt.system",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.globalization",
    "winrt.windows.graphics.imaging",
    "winrt.windows.media.ocr",
    "winrt.windows.storage",
    "winrt.windows.storage.streams",
)

CURATED_HIDDEN_IMPORTS = (
    "webview",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "neonize",
    "neonize.client",
    "neonize.events",
    "neonize.proto",
    "pythonnet",
    "clr_loader",
    "clr_loader.netfx",
    "clr_loader.types",
    "clr_loader.ffi",
    "pycparser.lextab",
    "pycparser.yacctab",
    "certifi",
    "sqlite3",
    "tkinter",
    "tkinter.ttk",
    "PIL",
    "openpyxl",
    "reportlab",
    "reportlab.graphics.barcode.code128",
    "labels.generator",
    "waha_discovery",
    "client_guard.ui",
    "msguard.hwid",
    # Local-first Windows OCR.  The winrt projections are imported lazily by
    # the native ocr unit, and PyWinRT's projection tables are data files, so
    # the generated manifest must name every namespace explicitly.
    "ocr.win_ocr",
    "winrt",
    "winrt.runtime",
    "winrt.system",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.globalization",
    "winrt.windows.graphics.imaging",
    "winrt.windows.media.ocr",
    "winrt.windows.storage",
    "winrt.windows.storage.streams",
)


# ---------------------------------------------------------------------------
# Console helpers
# ---------------------------------------------------------------------------
def _log(message: str) -> None:
    print(f"[build] {message}", flush=True)


def _step(number: int, total: int, title: str) -> None:
    print(f"\n=== [{number}/{total}] {title} ===", flush=True)


def _run(
    command: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    quiet: bool = False,
    stream: bool = False,
) -> subprocess.CompletedProcess:
    """Run a child process and raise with its output on failure.

    ``stream`` hands the child's stdout/stderr straight to the console (used
    for PyInstaller, whose progress is worth watching for several minutes).
    """
    printable = " ".join(str(part) for part in command)
    if not quiet:
        _log(f"$ {printable}")
    completed = subprocess.run(
        [str(part) for part in command],
        cwd=str(cwd or ROOT),
        env=env,
        text=True,
        capture_output=not stream,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    if completed.returncode != 0:
        tail = "\n".join(
            part.strip()
            for part in (completed.stdout, completed.stderr)
            if part and part.strip()
        )
        raise RuntimeError(
            f"command failed ({completed.returncode}): {printable}\n{tail[-4000:]}"
        )
    return completed


def _build_env() -> Dict[str, str]:
    """Environment for the toolchain: Anaconda's DLL folders first on PATH."""
    env = os.environ.copy()
    prefix = sysconfig.get_config_var("prefix") or sys.prefix
    for extra in (
        os.path.join(prefix, "Library", "bin"),
        os.path.join(prefix, "Library", "mingw-w64", "bin"),
        os.path.join(prefix, "DLLs"),
        prefix,
    ):
        if os.path.isdir(extra):
            env["PATH"] = extra + os.pathsep + env.get("PATH", "")
    if env.get("PYTHONOPTIMIZE"):
        # -OO strips pycparser's grammar docstrings and pythonnet dies with
        # "YaccError: Unable to build parser"; the spec pins optimize=0 too.
        raise SystemExit(
            "PYTHONOPTIMIZE is set - clear it (set PYTHONOPTIMIZE=) and rebuild"
        )
    return env


# ---------------------------------------------------------------------------
# Toolchain loading
# ---------------------------------------------------------------------------
def _load_protector():
    """Import ``tools/obfuscate_code.py`` without polluting ``sys.path``."""
    path = ROOT / "tools" / "obfuscate_code.py"
    spec = importlib.util.spec_from_file_location("ordercart_obfuscator", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Stage 1 - protection pass
# ---------------------------------------------------------------------------
def sync_version_file() -> None:
    """Mirror ``updater.APP_VERSION`` into the tracked ``VERSION`` file."""
    target = ROOT / "VERSION"
    current = ""
    if target.is_file():
        current = target.read_text(encoding="utf-8").strip()
    if current != APP_VERSION:
        target.write_text(APP_VERSION + "\n", encoding="utf-8")
        _log(f"VERSION synced to {APP_VERSION}")


def protection_pass(protector) -> None:
    """Write the obfuscated source tree that the native pass compiles."""
    _run([sys.executable, str(ROOT / "make_build_info.py")], quiet=True)
    protector.build_protected_tree(ROOT, PROTECTED)
    _validate_minified_javascript()


def _validate_minified_javascript() -> None:
    """``node --check`` the minified UI, and restore the source if it breaks.

    The minifier is comment/whitespace only, but a JS syntax check is cheap and
    turns a silently broken UI into an explicit, recoverable warning.
    """
    app_js = PROTECTED / "ui" / "app.js"
    if not app_js.is_file():
        return
    node = shutil.which("node")
    if not node:
        _log("node not found - skipping the JavaScript syntax check")
        return
    completed = subprocess.run(
        [node, "--check", str(app_js)],
        text=True,
        capture_output=True,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    if completed.returncode == 0:
        _log("minified ui/app.js passes node --check")
        return
    _log("minified ui/app.js failed node --check - keeping the original file")
    shutil.copy2(ROOT / "ui" / "app.js", app_js)


# ---------------------------------------------------------------------------
# Stage 2 - native compilation
# ---------------------------------------------------------------------------
def _nuitka_command(
    target: Path,
    output_dir: Path,
    includes: Iterable[str],
    include_packages: Iterable[str] = (),
) -> List[str]:
    command = [
        sys.executable,
        "-m",
        "nuitka",
        "--mode=module",
        str(target),
        f"--output-dir={output_dir}",
        "--remove-output",
        "--no-pyi-file",
        "--assume-yes-for-downloads",
        "--quiet",
    ]
    for name in includes:
        command.append(f"--include-module={name}")
    # Nuitka has no PyWinRT hook.  The OCR unit therefore carries the exact
    # projection packages (and their _table.pywinrt data) it can call at
    # runtime; the other first-party units do not pay for them.
    for name in include_packages:
        command.append(f"--include-package={name}")
        command.append(f"--include-package-data={name}")
    return command


def _take_pyd(output_dir: Path, stem: str, destination_dir: Path) -> Optional[Path]:
    """Move the ``<stem>*.pyd`` Nuitka produced into ``destination_dir``."""
    matches = sorted(output_dir.glob(f"{stem}*.pyd"))
    if not matches:
        return None
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / matches[0].name
    if destination.exists():
        destination.unlink()
    shutil.move(str(matches[0]), str(destination))
    return destination


def native_compile(protector, *, force_bytecode: bool = False) -> Dict[str, List[str]]:
    """Compile every first-party unit to machine code.

    Returns ``{"native": [...], "bytecode": [...]}`` for the build report.
    """
    report: Dict[str, List[str]] = {"native": [], "bytecode": []}
    if force_bytecode:
        _log("--skip-native: keeping obfuscated bytecode for every module")
        return report

    env = _build_env()
    scratch = ROOT / "build" / "nuitka"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    units: List[Tuple[str, Path, List[str]]] = []

    for package in protector.APP_PACKAGES:
        package_dir = PROTECTED / package
        if not package_dir.is_dir():
            continue
        submodules = sorted(
            f"{package}.{path.stem}"
            for path in package_dir.rglob("*.py")
            if path.name != "__init__.py"
        )
        units.append(
            (
                package,
                package_dir,
                submodules,
            )
        )

    for module in protector.APP_MODULES:
        module_path = PROTECTED / module
        if module_path.is_file():
            units.append((module_path.stem, module_path, []))

    for index, (name, target, includes) in enumerate(units, start=1):
        _log(f"({index}/{len(units)}) compiling {name} -> native")
        output_dir = scratch / name
        output_dir.mkdir(parents=True, exist_ok=True)
        started = time.time()
        try:
            completed = _run(
                _nuitka_command(
                    target,
                    output_dir,
                    includes,
                    include_packages=(
                        WINRT_PACKAGES if name == "ocr" else ()
                    ),
                ),
                cwd=PROTECTED,
                env=env,
                quiet=True,
            )
            pyd = _take_pyd(output_dir, name, PROTECTED)
            if pyd is None:
                raise RuntimeError(
                    f"Nuitka produced no .pyd for {name}\n"
                    f"{(completed.stdout or '')[-2000:]}"
                )
            # The unit's source and package directory must disappear: the
            # pyd already carries every submodule.
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            report["native"].append(name)
            _log(f"     {pyd.name} ({pyd.stat().st_size / 1024:.0f} KB, "
                 f"{time.time() - started:.0f}s)")
        except Exception as exc:  # noqa: BLE001 - one unit must not kill the build
            _log(f"     !! {name} could not be compiled natively: {exc}")
            report["bytecode"].append(name)

    shutil.rmtree(scratch, ignore_errors=True)
    return report


def bytecode_pass(protector) -> None:
    """Compile whatever native_compile left behind into sourceless ``.pyc``."""
    import py_compile

    remaining = sorted(PROTECTED.rglob("*.py"))
    for path in remaining:
        pyc = path.with_suffix(".pyc")
        py_compile.compile(
            str(path),
            cfile=str(pyc),
            doraise=True,
            optimize=0,
        )
        path.unlink()
        _log(f"bytecode: {path.relative_to(PROTECTED)} -> {pyc.name}")
    if remaining:
        # A package whose __init__ survived keeps its directory; nothing else
        # in the tree is plain source at this point.
        _log(f"bytecode fallback used for {len(remaining)} file(s)")


# ---------------------------------------------------------------------------
# Hidden imports (PyInstaller cannot read a .pyd)
# ---------------------------------------------------------------------------
def write_import_manifest(protector) -> Path:
    """Scan the source tree and persist every import PyInstaller must bundle."""
    stdlib = set(sys.stdlib_module_names)
    first_party = {Path(module).stem for module in protector.APP_MODULES}
    first_party |= set(protector.APP_PACKAGES)

    files: List[Path] = [ROOT / module for module in protector.APP_MODULES]
    for package in protector.APP_PACKAGES:
        files.extend(sorted((ROOT / package).rglob("*.py")))

    hidden: Set[str] = set(CURATED_HIDDEN_IMPORTS)
    seen_files = 0
    for path in files:
        if not path.is_file():
            continue
        seen_files += 1
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: List[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                if not name or name.startswith("__"):
                    continue
                top = name.split(".")[0]
                if top in first_party:
                    hidden.add(top)
                elif top in stdlib:
                    hidden.add(name)
                else:
                    hidden.add(top)
                    hidden.add(name)

    payload = {
        "generated_by": "tools/build_portable.py",
        "scanned_files": seen_files,
        "hiddenimports": sorted(hidden),
    }
    target = PROTECTED / "build_imports.json"
    target.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    _log(f"hidden-import manifest: {len(payload['hiddenimports'])} entries")
    return target


# ---------------------------------------------------------------------------
# Stage 3 - PyInstaller
# ---------------------------------------------------------------------------
def pyinstaller_build() -> None:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    if WORK.exists():
        shutil.rmtree(WORK)
    STAGE.mkdir(parents=True, exist_ok=True)

    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        str(SPEC),
        f"--distpath={STAGE}",
        f"--workpath={WORK}",
    ]
    _run(command, env=_build_env(), stream=True)


# ---------------------------------------------------------------------------
# Stage 4 - portable assembly
# ---------------------------------------------------------------------------
def _copy_support_files() -> None:
    for name in ("OrderCart.exe.config", "app.ico", "VERSION", "build_info.json"):
        source = ROOT / name
        if source.is_file():
            shutil.copy2(source, RELEASE / name)

    example = ROOT / "config.example.yaml"
    if example.is_file():
        shutil.copy2(example, RELEASE / "config.example.yaml")

    readme = ROOT / "installer" / "README-PORTABLE.txt"
    if readme.is_file():
        shutil.copy2(readme, RELEASE / "README-PORTABLE.txt")


def _write_signed_asset_manifest() -> None:
    """Build ``asset_manifest.json`` + its RSA signature (Layer 4).

    The runtime anti-tamper check (``integrity.preflight``) refuses a shipped
    build whose manifest is missing or unsigned, so this driver must produce
    both copies - root and ``_internal/`` - signed with the seller's offline
    key.  The key is loaded through ``build_pipeline.build_release`` so both
    pipelines share one loader and one failure mode.
    """
    import importlib
    import sys as _sys

    if str(ROOT) not in str(_sys.path):
        _sys.path.insert(0, str(ROOT))
    bp = importlib.import_module("build_pipeline.build_release")
    integrity = bp.integrity

    critical = [
        name for name in bp.CRITICAL_PREFIXES
        if any((RELEASE / "_internal").rglob(name + "*.pyd"))
    ] or list(bp.CRITICAL_PREFIXES)
    manifest = integrity.build_manifest(
        str(RELEASE),
        version=APP_VERSION,
        critical=critical,
        patterns=("ui", "_internal/ui"),
        also=("VERSION", "build_info.json", "OrderCart.exe.config"),
        built="",
    )
    bp._write_manifest_copies(RELEASE, manifest)
    _log(f"asset manifest: {len(manifest['files'])} files "
         f"({len(manifest['critical'])} critical) - signed")


def _purge_dev_artefacts() -> None:
    """Remove anything a previous launch (or PyInstaller) left behind."""
    for name in DEV_ARTEFACTS:
        target = RELEASE / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink()
    for leftover in RELEASE.rglob("__pycache__"):
        if leftover.is_dir():
            shutil.rmtree(leftover, ignore_errors=True)


def assemble_portable() -> None:
    bundle = STAGE / APP_NAME
    if not (bundle / f"{APP_NAME}.exe").is_file():
        raise SystemExit(f"PyInstaller produced no {APP_NAME}.exe in {bundle}")

    if RELEASE.exists():
        try:
            shutil.rmtree(RELEASE)
        except PermissionError as exc:  # pragma: no cover - locked exe
            raise SystemExit(
                f"dist/{RELEASE.name} is locked - close OrderCart.exe and retry ({exc})"
            )
    RELEASE.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(bundle, RELEASE)
    _copy_support_files()
    _purge_dev_artefacts()


# ---------------------------------------------------------------------------
# Audit + archive
# ---------------------------------------------------------------------------
def _first_party_names(protector) -> Set[str]:
    names = {Path(module).stem for module in protector.APP_MODULES}
    names |= set(protector.APP_PACKAGES)
    return names


def _is_first_party(relative: Path, first_party: Set[str]) -> bool:
    """True when ``relative`` is something this repository authored.

    ``main_web.cp312-win_amd64.pyd`` (stem ``main_web``) and anything inside
    ``_internal/core/`` are first-party; ``_internal/cv2.cp312-win_amd64.pyd``
    and ``_internal/cv2/__init__.py`` are a dependency's and are left alone.
    """
    parts = relative.parts
    if not parts:
        return False
    if relative.name.split(".")[0] in first_party:
        return True
    if parts[0] in first_party:
        return True
    if len(parts) > 1 and parts[0] == "_internal" and parts[1] in first_party:
        return True
    return False


def dependency_python_files(protector) -> List[Path]:
    """Dependency-owned ``.py`` files (OpenCV ships its loader as source)."""
    first_party = _first_party_names(protector)
    return [
        path
        for path in RELEASE.rglob("*.py")
        if path.is_file() and not _is_first_party(path.relative_to(RELEASE), first_party)
    ]


def audit_release(protector, *, allow_bytecode: bool = False) -> List[str]:
    """Return a list of problems found in the assembled package."""
    problems: List[str] = []
    first_party = _first_party_names(protector)

    for path in RELEASE.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(RELEASE)
        name = path.name
        parts = relative.parts

        if name.endswith(".py") and _is_first_party(relative, first_party):
            problems.append(f"Python source in package: {relative}")
        elif ".pyc" in name and not allow_bytecode and _is_first_party(relative, first_party):
            problems.append(f"Application bytecode in package: {relative}")
        elif name in {"config.yaml", ".env"}:
            problems.append(f"developer config in package: {relative}")
        elif name in {"clients.json", "git.json", "config.dat"}:
            # Task 3.2: the KeyMaker's client list, Gist config and DPAPI
            # blob are seller-side secrets - they must never ship.
            problems.append(f"seller secret in package: {relative}")
        elif name.endswith(".pem") or name.endswith(".key"):
            # Key material is a leak - except a dependency's own data files
            # (certifi's CA bundle ships a legitimate .pem under _internal/).
            if not (parts[0] == "_internal" and len(parts) > 2):
                problems.append(f"key material in package: {relative}")
        elif any(part in {".git", "tests", ".pytest_cache"} for part in parts):
            problems.append(f"developer folder in package: {relative}")

    for required in (
        f"{APP_NAME}.exe",
        "OrderCart.exe.config",
        "_internal",
        "config.example.yaml",
        "README-PORTABLE.txt",
        "asset_manifest.json",
        "asset_manifest.json.sig",
        "_internal/asset_manifest.json",
        "_internal/asset_manifest.json.sig",
    ):
        if not (RELEASE / required).exists():
            problems.append(f"missing from package: {required}")

    # The release updater is a first-party native unit: if it silently fell
    # back to bytecode (or was not compiled at all) the shipped app cannot
    # check for updates.  ``--skip-native`` debug builds are the only exception.
    module_suffix = ".pyc" if allow_bytecode else ".pyd"
    if not any(RELEASE.rglob(f"updater*{module_suffix}")):
        problems.append(
            f"missing updater module from Nuitka build (updater*{module_suffix})"
        )

    return problems


def _sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Stage 5b - signed release manifest (Task 1.1 - Critical #2)
# ---------------------------------------------------------------------------
#: Where the seller's offline RSA key lives, tried in order (the KeyMaker's
#: ``sign_cli.py`` looks at the same paths).
_SIGNING_KEY_CANDIDATES = (
    ROOT / "admin_keymaker" / "private.pem",
    ROOT / "msguard_keys" / "private.pem",
)

#: The canonical message the in-app updater verifies the signature against.
#: Kept byte-for-byte identical to ``updater._manifest_message``.
MANIFEST_MESSAGE_HEADER = "ordercart-release-manifest-v1"


def _load_signing_key():
    """The seller's RSA private key, or a hard build failure.

    A release without a signature must never be produced: the client refuses
    unsigned releases (``updater.verify_signed_release``), so an unsigned
    artifact would silently ship an un-updatable app.
    """
    import importlib

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        rsa = importlib.import_module("msguard.rsa")
    except ImportError as exc:  # pragma: no cover - repo layout problem
        raise SystemExit(f"cannot import msguard.rsa: {exc}")
    for candidate in _SIGNING_KEY_CANDIDATES:
        if candidate.is_file():
            try:
                return rsa.load_private_key(candidate.read_text(encoding="utf-8"))
            except Exception as exc:
                raise SystemExit(f"cannot read the signing key {candidate}: {exc}")
    raise SystemExit(
        "no signing key found - expected admin_keymaker/private.pem or "
        "msguard_keys/private.pem; an unsigned release can never be installed"
    )


def manifest_message(manifest: Dict[str, object]) -> str:
    """The exact bytes the RSA signature commits to (matches the client)."""
    return "\n".join(
        [
            MANIFEST_MESSAGE_HEADER,
            str(manifest.get("version") or ""),
            str(manifest.get("tag") or ""),
            str(manifest.get("asset_name") or ""),
            str(manifest.get("sha256") or ""),
            str(manifest.get("size") or ""),
        ]
    )


def write_signed_manifest(tag: Optional[str] = None) -> Tuple[Path, Path]:
    """Sign ``dist/release_manifest.json`` + ``.sig``; return their paths.

    The manifest commits to the ZIP's exact name, SHA-256 and size.  The
    client (``updater.verify_signed_release``) refuses any release whose
    manifest does not verify against the embedded seller public key, so this
    is what turns the updater's SHA-256 check into an authenticity check.
    """
    import importlib

    if not ARCHIVE.is_file():
        raise SystemExit(f"cannot sign a manifest without {ARCHIVE.name}")
    if not tag:
        tag = f"v{APP_VERSION}"
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    rsa = importlib.import_module("msguard.rsa")
    key = _load_signing_key()

    manifest: Dict[str, object] = {
        "version": APP_VERSION,
        "tag": tag,
        "asset_name": ARCHIVE.name,
        "sha256": _sha256(ARCHIVE),
        "size": ARCHIVE.stat().st_size,
    }
    message = manifest_message(manifest).encode("utf-8")
    signature = rsa.sign(key, message)

    manifest_path = ROOT / "dist" / "release_manifest.json"
    sig_path = ROOT / "dist" / "release_manifest.json.sig"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    # The client reads the signature as plain base64 (one line, no PEM).
    import base64 as _b64

    sig_path.write_text(
        _b64.b64encode(signature).decode("ascii") + "\n", encoding="ascii"
    )
    _log(f"signed manifest: {_display_path(manifest_path)} + .sig "
         f"(key id {key.key_id})")
    return manifest_path, sig_path


def _display_path(path: Path) -> str:
    """``dist/...`` when the file is inside the repo, absolute otherwise."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def write_archive() -> None:
    if ARCHIVE.exists():
        ARCHIVE.unlink()
    with zipfile.ZipFile(ARCHIVE, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(RELEASE.rglob("*")):
            if path.is_file():
                archive.write(path, Path(RELEASE.name) / path.relative_to(RELEASE))
    _log(f"archive: {_display_path(ARCHIVE)} "
         f"({ARCHIVE.stat().st_size / (1024 * 1024):.1f} MB)")

    # The in-app updater downloads this file beside the ZIP and refuses a
    # mismatch before it touches the install.  Keep the standard sha256sum
    # layout: "<64 hex>  <filename>".
    CHECKSUMS.write_text(
        f"{_sha256(ARCHIVE)}  {ARCHIVE.name}\n", encoding="utf-8"
    )
    _log(f"checksums: {_display_path(CHECKSUMS)} ({ARCHIVE.name})")


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------
def preflight(*, need_native: bool = True) -> None:
    if sys.version_info < (3, 11):
        raise SystemExit("Python 3.11+ is required")
    if sys.maxsize <= 2**32:
        raise SystemExit("a 64-bit Python is required")
    missing = []
    for module in ("PyInstaller", "webview"):
        if importlib.util.find_spec(module) is None:
            missing.append(module)
    if need_native and importlib.util.find_spec("nuitka") is None:
        missing.append("nuitka")
    if missing:
        raise SystemExit("missing build dependency: " + ", ".join(missing))
    if not SPEC.is_file():
        raise SystemExit(f"missing spec: {SPEC}")
    if not (ROOT / "OrderCart.exe.config").is_file():
        raise SystemExit("missing OrderCart.exe.config (the .NET loadFromRemoteSources switch)")


def _print_summary(
    report: Dict[str, List[str]], problems: List[str], protector
) -> None:
    print("\n================ BUILD SUMMARY ================")
    print(f"version        : {APP_VERSION}")
    print(f"native modules : {len(report['native'])}")
    for name in report["native"]:
        print(f"    .pyd  {name}")
    if report["bytecode"]:
        print(f"bytecode fallback: {len(report['bytecode'])}")
        for name in report["bytecode"]:
            print(f"    .pyc  {name}")
    third_party = dependency_python_files(protector)
    if third_party:
        print(f"dependency .py files kept: {len(third_party)} "
              f"(e.g. {third_party[0].relative_to(RELEASE)})")
    if problems:
        print("\nLEAKS FOUND:")
        for problem in problems:
            print(f"    !! {problem}")
    else:
        print("\nno application source, bytecode or developer data in the package")
    print(f"release : {RELEASE.relative_to(ROOT)}")
    if ARCHIVE.is_file():
        print(f"archive : {ARCHIVE.relative_to(ROOT)}")
    if CHECKSUMS.is_file():
        print(f"checksums: {CHECKSUMS.relative_to(ROOT)}")
    print("==============================================")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--skip-native",
        action="store_true",
        help="debug only: ship obfuscated .pyc instead of Nuitka .pyd",
    )
    parser.add_argument("--no-zip", action="store_true", help="skip the .zip archive")
    parser.add_argument(
        "--keep-stage",
        action="store_true",
        help="keep build/portable_stage for inspection",
    )
    args = parser.parse_args(argv)

    started = time.time()
    preflight(need_native=not args.skip_native)
    sync_version_file()
    protector = _load_protector()

    total = 5
    _step(1, total, "Version + protection pass (docstrings, strings, JavaScript)")
    protection_pass(protector)

    _step(2, total, "Native compilation (Nuitka -> machine code)")
    report = native_compile(protector, force_bytecode=args.skip_native)
    if args.skip_native:
        bytecode_pass(protector)
    elif report["bytecode"]:
        # Task 3.2: Nuitka's silent .pyc fallback is gone.  Readable bytecode
        # in a release is a protection leak; install the MSVC/Clang toolchain
        # and rebuild, or pass --skip-native explicitly for a debug build.
        raise SystemExit(
            "Nuitka could not compile these units: "
            + ", ".join(report["bytecode"])
            + " - a release must be fully native (fix the toolchain, or use "
            "--skip-native for an explicitly unsigned debug build)"
        )

    _step(3, total, "Hidden imports + PyInstaller bundle")
    write_import_manifest(protector)
    pyinstaller_build()

    _step(4, total, "Portable assembly")
    assemble_portable()
    # Layer 4: the runtime anti-tamper check refuses an unsigned manifest, so
    # the signed asset manifest is built with the assembly, not after it.
    _write_signed_asset_manifest()

    _step(5, total, "Audit + archive")
    problems = audit_release(protector, allow_bytecode=args.skip_native)
    if problems:
        # Task 3.2: a failing audit DELETES every artifact it produced.  A
        # leaked build must never sit in dist/ waiting for a careless ship.
        for stale in (ARCHIVE, CHECKSUMS, ROOT / "dist" / "release_manifest.json",
                      ROOT / "dist" / "release_manifest.json.sig"):
            try:
                if stale.is_file():
                    stale.unlink()
                    _log(f"deleted stale artifact: {_display_path(stale)}")
            except OSError:
                pass
        if not args.keep_stage:
            shutil.rmtree(STAGE, ignore_errors=True)
            shutil.rmtree(WORK, ignore_errors=True)
        _print_summary(report, problems, protector)
        return 1
    if not args.no_zip:
        write_archive()
        # Task 1.1: sign the release manifest.  Hard failure when the seller's
        # private key is missing: an unsigned ZIP can never be installed, so
        # producing one would silently ship an un-updatable app.
        write_signed_manifest()
    if not args.keep_stage:
        shutil.rmtree(STAGE, ignore_errors=True)
        shutil.rmtree(WORK, ignore_errors=True)

    _print_summary(report, problems, protector)
    _log(f"finished in {time.time() - started:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
