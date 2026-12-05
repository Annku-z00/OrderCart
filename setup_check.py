"""
setup_check.py
==============

First-run environment checks for the portable build.

A customer who unzips the portable package onto a fresh Windows machine has
none of the pieces OrderCart needs:

* **Microsoft Edge WebView2** — the window itself cannot be created without it,
  so this check runs *before* ``webview.start()`` and asks through a native
  message box (the HTML UI is not available yet);
* **Docker Desktop** and its engine — WAHA runs in a container;
* **WAHA** — the WhatsApp API the app talks to.

Google Lens is *not* an install: OCR is a cloud call, so the only requirement
is internet (reported as a warning, never a blocker).

``installer/waha-setup.ps1`` already knows how to install Docker, start the
engine, pull the WAHA image, create the container and write the API key into
``config.yaml``.  This module only decides *what is missing* and *how to start
that script*; it never installs anything by itself except WebView2, which has
to happen before the UI exists.

The wizard is meant to run **once**: :func:`mark_setup_done` writes
``state/setup_complete.json`` *and* the ``setup.first_time_setup_completed``
flag in ``config.yaml``, and :func:`is_first_run` reads both back.  A closed
Docker Desktop is a *runtime* problem (:func:`runtime_health` /
:func:`start_engine`), never a reason to show the wizard again.

Everything here is standard library only and injectable, so the whole module
is unit-tested without Docker, WAHA, a network or a Windows registry.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

#: WebView2 runtime GUID used by the Edge updater (same one the installer uses).
WEBVIEW2_CLIENT = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"

#: Official Microsoft Evergreen bootstrapper (the link the .iss uses too).
WEBVIEW2_DOWNLOAD = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"

#: Human-facing links shown in the setup dialog.
DOCKER_DOWNLOAD = "https://www.docker.com/products/docker-desktop/"

#: Written next to the state database once the wizard has been handled.
MARKER_NAME = "setup_complete.json"

#: The WAHA container ``installer/waha-setup.ps1`` creates.
WAHA_CONTAINER = "ordercart-waha"

#: ``docker start`` may pull a stopped container up in a few seconds; the
#: Docker Desktop case is handled by launching the desktop app instead.
ENGINE_START_TIMEOUT = 60.0

#: Never let a missing tool make start-up wait more than this.
DOCKER_CLI_TIMEOUT = 6.0
DOCKER_ENGINE_TIMEOUT = 10.0
WAHA_TIMEOUT = 3.0
INTERNET_TIMEOUT = 2.5

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------------------------------------------------------------------
# low-level probes (all injectable from the tests)
# ---------------------------------------------------------------------------
def _run(args: List[str], timeout: float) -> tuple:
    """Run a command quietly; return ``(returncode, output)`` and never raise."""
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except Exception:
        return 1, ""


def webview2_installed() -> bool:
    """Is the WebView2 Evergreen runtime present for this machine or user?"""
    if os.name != "nt":  # pragma: no cover - the product is Windows-only
        return True
    try:
        import winreg
    except ImportError:  # pragma: no cover - defensive
        return True

    keys = (
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\\" + WEBVIEW2_CLIENT),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SOFTWARE\Microsoft\EdgeUpdate\Clients\\" + WEBVIEW2_CLIENT),
        (winreg.HKEY_CURRENT_USER,
         r"Software\Microsoft\EdgeUpdate\Clients\\" + WEBVIEW2_CLIENT),
    )
    for hive, subkey in keys:
        try:
            with winreg.OpenKey(hive, subkey):
                return True
        except OSError:
            continue

    # Fallback: the runtime folder itself (a per-user install may not register).
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if not base:
            continue
        app_dir = os.path.join(base, "Microsoft", "EdgeWebView", "Application")
        try:
            if os.path.isdir(app_dir) and os.listdir(app_dir):
                return True
        except OSError:
            continue
    return False


def docker_cli_installed(run: Callable[[List[str], float], tuple] = _run) -> bool:
    code, _ = run(["docker", "--version"], DOCKER_CLI_TIMEOUT)
    return code == 0


def docker_engine_running(run: Callable[[List[str], float], tuple] = _run) -> bool:
    code, _ = run(
        ["docker", "info", "--format", "{{.ServerVersion}}"], DOCKER_ENGINE_TIMEOUT
    )
    return code == 0


def _provider(config: Optional[Dict[str, Any]]) -> str:
    """The configured WhatsApp transport (``neonize`` or ``waha``)."""
    api_cfg = ((config or {}).get("whatsapp_api") or {})
    return str(api_cfg.get("provider") or "neonize").strip().lower()


def neonize_installed() -> bool:
    """True when the in-process WhatsApp transport is importable.

    ``find_spec`` only answers "is the package there": it never loads the
    native Go core, so the probe stays as cheap as the registry checks.
    """
    try:
        import importlib.util

        return importlib.util.find_spec("neonize") is not None
    except Exception:  # pragma: no cover - defensive
        return False


def neonize_account_statuses(state_dir: str = "state") -> List[Dict[str, str]]:
    """Read the account statuses from ``state/wa_session.db`` (stdlib only).

    neonize runs in-process, so there is no server to ping: a linked account
    is a row in the local session registry whose status reached ``WORKING``.
    The probe never creates the store — a missing file simply means "not
    linked yet".
    """
    import sqlite3

    path = os.path.join(state_dir, "wa_session.db")
    if not os.path.isfile(path):
        return []
    try:
        conn = sqlite3.connect(path, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT account, status, push_name FROM accounts ORDER BY account"
            ).fetchall()
        finally:
            conn.close()
    except Exception:  # pragma: no cover - a status read must never raise
        return []
    return [
        {
            "name": str(row[0] or ""),
            "status": str(row[1] or ""),
            "me": str(row[2] or ""),
        }
        for row in rows
        if row and row[0]
    ]


def waha_reachable(base_url: str, api_key: str, timeout: float = WAHA_TIMEOUT) -> bool:
    """True when a local WAHA answers ``GET /api/sessions``."""
    try:
        import waha_discovery

        found = waha_discovery.detect(
            current_base_url=base_url,
            current_api_key=api_key,
            timeout=timeout,
        )
        return bool(found.get("found"))
    except Exception:
        return False


def internet_available(timeout: float = INTERNET_TIMEOUT) -> bool:
    """Best-effort reachability check (OCR needs the network, nothing more)."""
    try:
        request = urllib.request.Request(
            "https://www.google.com/generate_204", method="HEAD"
        )
        with urllib.request.urlopen(request, timeout=timeout):
            return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# the first-run marker
# ---------------------------------------------------------------------------
def marker_path(root: str) -> str:
    return os.path.join(root, "state", MARKER_NAME)


def setup_completed_in_config(config: Optional[Dict[str, Any]]) -> bool:
    """Is the ``setup.first_time_setup_completed`` flag set in ``config.yaml``?"""
    section = (config or {}).get("setup") or {}
    if not isinstance(section, dict):
        return False
    return bool(section.get("first_time_setup_completed"))


def is_first_run(root: str, config: Optional[Dict[str, Any]] = None) -> bool:
    """True until the wizard was handled — by either persistent record.

    Two records exist on purpose: ``state/setup_complete.json`` sits next to
    the state database (a quick file check, works even with an unreadable
    config) and ``setup.first_time_setup_completed`` in ``config.yaml``
    survives a deleted ``state/`` folder.  A closed Docker Desktop must never
    make this true again.
    """
    if os.path.isfile(marker_path(root)):
        return False
    return not setup_completed_in_config(config)


def mark_setup_done(root: str, extra: Optional[Dict[str, Any]] = None) -> str:
    """Record that the wizard was handled; return the marker path.

    The caller (:meth:`main_web.Api.mark_setup_done`) also writes the
    ``setup.first_time_setup_completed`` flag into ``config.yaml`` — this
    module stays stdlib-only and never parses YAML.
    """
    path = marker_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload: Dict[str, Any] = {"completed_at": datetime.now().isoformat(timespec="seconds")}
    if extra:
        payload.update(extra)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
    return path


# ---------------------------------------------------------------------------
# runtime health (dashboard badge) — *not* the installation check
# ---------------------------------------------------------------------------
def _api_settings(config: Optional[Dict[str, Any]]) -> tuple:
    api_cfg = ((config or {}).get("whatsapp_api") or {})
    base_url = str(api_cfg.get("base_url") or "http://localhost:3000")
    api_key = str(api_cfg.get("api_key") or "")
    return base_url, api_key


def configured_api_answers(
    base_url: str, api_key: str, timeout: float = WAHA_TIMEOUT
) -> bool:
    """True when *this* URL answers ``GET /api/sessions`` — no port probing.

    :func:`waha_reachable` deliberately scans the loopback ports, which is
    right for auto-detect but wrong for the dashboard badge: a WAHA on another
    port would read "online" while every run fails against the configured URL.
    """
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return False
    headers = {"Accept": "application/json"}
    if api_key:
        # WAHA default, plus the ``apikey`` spelling some builds expect.
        headers["X-Api-Key"] = api_key
        headers["apikey"] = api_key
    try:
        request = urllib.request.Request(
            url + "/api/sessions", headers=headers, method="GET"
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= int(getattr(response, "status", 200) or 200) < 300
    except Exception:
        return False


def runtime_health(
    config: Optional[Dict[str, Any]] = None,
    *,
    state_dir: str = "state",
    waha: Optional[Callable[[], bool]] = None,
    docker_engine: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Is the WhatsApp transport usable *right now*?  (Dashboard badge.)

    Deliberately separate from :func:`environment_status`: installation is a
    one-time question, this one is asked on every start.  With ``neonize``
    there is no Docker container or HTTP server to probe, so the answer comes
    from the local session registry: an account that finished pairing reads
    online.
    """
    base_url, api_key = _api_settings(config)
    provider = _provider(config)
    if provider == "neonize":
        accounts = neonize_account_statuses(state_dir)
        linked = [
            a for a in accounts
            if a.get("status", "").upper() in ("WORKING", "STARTED")
        ]
        if linked:
            return {
                "online": True,
                "waha": False,
                "docker": False,
                "provider": "neonize",
                "base_url": "",
                "accounts": accounts,
                "error": "",
            }
        return {
            "online": False,
            "waha": False,
            "docker": False,
            "provider": "neonize",
            "base_url": "",
            "accounts": accounts,
            "error": (
                "WhatsApp is not linked yet — open Settings → Accounts and "
                "scan the QR code."
            ),
        }

    waha = waha or (lambda: configured_api_answers(base_url, api_key))
    docker_engine = docker_engine or docker_engine_running

    try:
        if waha():
            return {
                "online": True,
                "waha": True,
                "docker": True,
                "provider": "waha",
                "base_url": base_url,
                "error": "",
            }
    except Exception:  # pragma: no cover - probes never raise
        pass

    has_engine = False
    try:
        has_engine = bool(docker_engine())
    except Exception:  # pragma: no cover - probes never raise
        has_engine = False

    return {
        "online": False,
        "waha": False,
        "docker": has_engine,
        "provider": "waha",
        "base_url": base_url,
        "error": (
            "WAHA is not answering" if has_engine else "Docker engine is not running"
        ),
        "container": WAHA_CONTAINER,
    }


def docker_desktop_candidates() -> List[str]:
    """Where Docker Desktop usually lives on Windows."""
    paths: List[str] = []
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("LOCALAPPDATA")):
        if not base:
            continue
        paths.append(os.path.join(base, "Docker", "Docker", "Docker Desktop.exe"))
    return paths


def _open_docker_desktop(opener: Optional[Callable[[str], bool]] = None) -> bool:
    """Launch Docker Desktop; True when one of the known paths was started."""
    opener = opener or (lambda path: _startfile(path))
    for path in docker_desktop_candidates():
        if os.path.isfile(path):
            try:
                if opener(path):
                    return True
            except Exception:  # pragma: no cover - defensive
                continue
    return False


def _startfile(path: str) -> bool:
    try:
        if os.name == "nt":
            os.startfile(path)  # type: ignore[attr-defined]
            return True
        return False
    except Exception:  # pragma: no cover - defensive
        return False


def start_engine(
    container: str = WAHA_CONTAINER,
    run: Callable[[List[str], float], tuple] = _run,
    opener: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Any]:
    """Dashboard "Start Engine": bring the WAHA container back up.

    Three outcomes, all reported as ``action`` so the UI can word the result:

    * ``container_started`` — the container existed and Docker started it;
    * ``docker_desktop_started`` — the daemon itself was down, so Docker
      Desktop was launched (it needs a minute before WAHA can answer);
    * ``missing_container`` — Docker is up but the WAHA container was never
      created: that *is* an installation job (Settings → Run setup check).

    Never raises.
    """
    code, output = run(["docker", "start", container], ENGINE_START_TIMEOUT)
    if code == 0:
        return {
            "ok": True,
            "action": "container_started",
            "container": container,
            "message": "WhatsApp engine starting — press Reconnect in a moment.",
        }

    # The container command failed.  Is the daemon up at all?
    engine_code, _ = run(
        ["docker", "info", "--format", "{{.ServerVersion}}"], DOCKER_ENGINE_TIMEOUT
    )
    if engine_code != 0:
        launched = _open_docker_desktop(opener)
        return {
            "ok": launched,
            "action": "docker_desktop_started" if launched else "failed",
            "container": container,
            "error": (
                "Docker Desktop is not running. It is starting now — WAHA "
                "needs about a minute, then press Reconnect."
                if launched
                else "Docker Desktop is not running and could not be started. "
                     "Open it from the Start menu, then press Reconnect."
            ),
        }

    listing_code, listing = run(
        ["docker", "ps", "-a", "--filter", "name=^/%s$" % container,
         "--format", "{{.Names}}"],
        DOCKER_CLI_TIMEOUT,
    )
    if container not in (listing or ""):
        return {
            "ok": False,
            "action": "missing_container",
            "container": container,
            "error": (
                "The WhatsApp engine container is not installed yet — open "
                "Settings → Run setup check and press Install everything."
            ),
        }

    return {
        "ok": False,
        "action": "failed",
        "container": container,
        "error": (output or "").strip()[:400] or "Docker could not start the container.",
    }


# ---------------------------------------------------------------------------
# status aggregation
# ---------------------------------------------------------------------------
def _check(key: str, label: str, ok: bool, detail: str, *, required: bool = True,
           hint: str = "") -> Dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "status": "ok" if ok else ("missing" if required else "warn"),
        "detail": detail,
        "hint": hint,
        "required": required,
    }


def environment_status(
    root: str,
    config: Optional[Dict[str, Any]] = None,
    *,
    webview2: Optional[Callable[[], bool]] = None,
    docker_cli: Optional[Callable[[], bool]] = None,
    docker_engine: Optional[Callable[[], bool]] = None,
    waha: Optional[Callable[[], bool]] = None,
    internet: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Collect every first-run check into one JSON-friendly dict."""
    config = config or {}
    api_cfg = config.get("whatsapp_api", {}) or {}
    base_url = str(api_cfg.get("base_url") or "http://localhost:3000")
    api_key = str(api_cfg.get("api_key") or "")
    provider = _provider(config)

    webview2 = webview2 or webview2_installed
    internet = internet or internet_available

    if provider == "neonize":
        # The in-process transport needs no Docker, no container and no HTTP
        # server: only the window runtime, the Python package and internet.
        has_wv2 = bool(webview2())
        has_neon = neonize_installed()
        has_net = bool(internet())
        checks = [
            _check("webview2", "Microsoft Edge WebView2", has_wv2,
                   "Installed" if has_wv2 else "Not installed",
                   hint="Needed to draw the window"),
            _check("neonize", "WhatsApp engine (neonize)", has_neon,
                   "Installed" if has_neon else "Not installed",
                   hint="Runs the WhatsApp protocol in-process — no Docker"),
            _check("internet", "Internet (Google Lens OCR)", has_net,
                   "Online" if has_net else "Offline — OCR will fail",
                   required=False, hint="OCR runs in the cloud"),
        ]
        complete = all(c["status"] == "ok" for c in checks if c["required"])
        first_run = is_first_run(root, config)
        return {
            "first_run": first_run,
            "first_time_setup_completed": not first_run,
            "complete": complete,
            "provider": "neonize",
            "base_url": "",
            "checks": checks,
        }

    docker_cli = docker_cli or docker_cli_installed
    docker_engine = docker_engine or docker_engine_running
    waha = waha or (lambda: waha_reachable(base_url, api_key))

    has_wv2 = bool(webview2())
    has_cli = bool(docker_cli())
    has_engine = has_cli and bool(docker_engine())
    has_waha = has_engine and bool(waha())
    has_net = bool(internet())

    checks = [
        _check("webview2", "Microsoft Edge WebView2", has_wv2,
               "Installed" if has_wv2 else "Not installed",
               hint="Needed to draw the window"),
        _check("docker", "Docker Desktop", has_cli,
               "Installed" if has_cli else "Not installed",
               hint="Runs the WhatsApp engine"),
        _check("docker_engine", "Docker engine", has_engine,
               "Running" if has_engine else ("Stopped" if has_cli else "Docker missing"),
               hint="Start Docker Desktop"),
        _check("waha", "WhatsApp engine (WAHA)", has_waha,
               "Reachable at " + base_url if has_waha else "Not reachable",
               hint="Set up via the button below"),
        _check("internet", "Internet (Google Lens OCR)", has_net,
               "Online" if has_net else "Offline — OCR will fail",
               required=False, hint="OCR runs in the cloud"),
    ]
    complete = all(c["status"] == "ok" for c in checks if c["required"])
    first_run = is_first_run(root, config)
    return {
        "first_run": first_run,
        # The explicit flag, so the UI can mirror it into localStorage and
        # never probe again.
        "first_time_setup_completed": not first_run,
        "complete": complete,
        "provider": "waha",
        "base_url": base_url,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# running the engine setup
# ---------------------------------------------------------------------------
def setup_script_path(root: str) -> Optional[str]:
    """Locate ``waha-setup.ps1`` in a built bundle or a source checkout."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "installer", "waha-setup.ps1"))
    candidates.append(os.path.join(root, "installer", "waha-setup.ps1"))
    candidates.append(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "installer", "waha-setup.ps1")
    )
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def launch_engine_setup(root: str) -> Dict[str, Any]:
    """Start ``waha-setup.ps1 -InstallDocker`` in its own console window.

    The script asks for UAC itself when it runs the Docker installer, so the
    app never needs to run elevated.
    """
    script = setup_script_path(root)
    if not script:
        return {"ok": False, "error": "installer/waha-setup.ps1 is missing from this build"}
    try:
        subprocess.Popen(
            [
                "powershell", "-ExecutionPolicy", "Bypass", "-NoProfile",
                "-NoExit", "-File", script, "-AppDir", root,
                "-InstallDocker", "-Interactive",
            ],
            cwd=root,
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "script": script}


# ---------------------------------------------------------------------------
# WebView2 (must happen before the window exists)
# ---------------------------------------------------------------------------
def _message_box(text: str, title: str, flags: int) -> int:
    try:
        import ctypes

        return int(ctypes.windll.user32.MessageBoxW(None, text, title, flags))
    except Exception:  # pragma: no cover - defensive
        return 0


def ask_install_webview2(title: str = "OrderCart") -> bool:
    """Native Yes/No prompt — the HTML UI cannot be used at this point."""
    MB_YESNO = 0x04
    MB_ICONWARNING = 0x30
    text = (
        "OrderCart needs Microsoft Edge WebView2 to draw its window.\n\n"
        "Install it now? (about 2 MB, downloaded from Microsoft)"
    )
    return _message_box(text, title, MB_YESNO | MB_ICONWARNING) == 6  # IDYES


def show_webview2_error(title: str = "OrderCart") -> None:
    MB_OK = 0x00
    MB_ICONERROR = 0x10
    text = (
        "Microsoft Edge WebView2 is still not installed, so OrderCart cannot "
        "start.\n\nInstall it from:\n" + WEBVIEW2_DOWNLOAD
    )
    _message_box(text, title, MB_OK | MB_ICONERROR)


def install_webview2(
    opener: Optional[Callable[[str, str], None]] = None,
    runner: Optional[Callable[[List[str]], int]] = None,
) -> bool:
    """Download the Evergreen bootstrapper and run it silently.

    Returns True when the runtime is present afterwards.  Every failure is
    swallowed — the caller re-checks and shows :func:`show_webview2_error`.
    """
    dest = os.path.join(tempfile.gettempdir(), "MicrosoftEdgeWebView2Setup.exe")

    def _download(url: str, path: str) -> None:
        urllib.request.urlretrieve(url, path)

    def _run_installer(args: List[str]) -> int:
        return subprocess.run(
            args, timeout=300, creationflags=_CREATE_NO_WINDOW
        ).returncode

    opener = opener or _download
    runner = runner or _run_installer
    try:
        opener(WEBVIEW2_DOWNLOAD, dest)
        runner([dest, "/silent", "/install"])
    except Exception:
        return False
    finally:
        try:
            if os.path.isfile(dest):
                os.remove(dest)
        except OSError:
            pass
    return webview2_installed()
