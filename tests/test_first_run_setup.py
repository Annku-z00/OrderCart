"""
tests/test_first_run_setup.py
=============================

The **first-run setup wizard**: a portable build has to tell the customer
which tools are missing (WebView2, Docker, WAHA) and offer one button that
installs them — on the very first start only.

Covered here:

* :mod:`setup_check` probes are injectable, so everything runs offline and
  without Docker / WAHA / a Windows registry;
* ``environment_status`` aggregates the five checks, marks the internet test
  as a warning (never a blocker) and says when the machine is ready;
* the first-run marker makes the wizard a once-only affair;
* ``install_webview2`` uses the injected downloader / runner and re-checks;
* ``setup_script_path`` / ``launch_engine_setup`` find the bundled
  ``installer/waha-setup.ps1`` (and fail cleanly when it is missing);
* the bridge (``Api.get_setup_status`` / ``run_setup_install`` /
  ``mark_setup_done`` / ``open_download_page``) is wired to the module;
* the UI half (overlay markup, CSS, JS bootstrap) and both PyInstaller specs
  bundle the script — asserted statically, since there is no JS test runner.
"""

from __future__ import annotations

import json
import os
import re

import pytest

import main_web
import setup_check
from main_web import Api

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI_DIR = os.path.join(ROOT, "ui")


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# environment_status
# ---------------------------------------------------------------------------
def _status(root, **overrides):
    probes = {
        "webview2": lambda: True,
        "docker_cli": lambda: True,
        "docker_engine": lambda: True,
        "waha": lambda: True,
        "internet": lambda: True,
    }
    probes.update(overrides)
    return setup_check.environment_status(root, {"whatsapp_api": {
        "provider": "waha", "base_url": "http://localhost:3001", "api_key": "k"
    }}, **probes)


def _by_key(status):
    return {c["key"]: c for c in status["checks"]}


def test_all_ready_means_complete(tmp_path):
    status = _status(str(tmp_path))
    assert status["complete"] is True
    assert status["first_run"] is True
    assert status["base_url"] == "http://localhost:3001"
    assert all(c["status"] == "ok" for c in status["checks"])


def test_missing_docker_blocks_and_names_the_gap(tmp_path):
    status = _status(str(tmp_path), docker_cli=lambda: False)
    checks = _by_key(status)
    assert status["complete"] is False
    assert checks["docker"]["status"] == "missing"
    # Without the CLI there is no engine and no WAHA either.
    assert checks["docker_engine"]["status"] == "missing"
    assert checks["waha"]["status"] == "missing"
    assert checks["webview2"]["status"] == "ok"


def test_stopped_engine_keeps_the_cli_green(tmp_path):
    checks = _by_key(_status(str(tmp_path), docker_engine=lambda: False))
    assert checks["docker"]["status"] == "ok"
    assert checks["docker_engine"]["detail"] == "Stopped"
    assert checks["waha"]["status"] == "missing"


def test_offline_is_a_warning_not_a_blocker(tmp_path):
    status = _status(str(tmp_path), internet=lambda: False)
    checks = _by_key(status)
    assert checks["internet"]["required"] is False
    assert checks["internet"]["status"] == "warn"
    assert status["complete"] is True


def test_webview2_missing_is_reported(tmp_path):
    checks = _by_key(_status(str(tmp_path), webview2=lambda: False))
    assert checks["webview2"]["status"] == "missing"
    assert checks["webview2"]["detail"] == "Not installed"


# ---------------------------------------------------------------------------
# first-run marker
# ---------------------------------------------------------------------------
def test_marker_starts_absent_then_records_completion(tmp_path):
    root = str(tmp_path)
    assert setup_check.is_first_run(root) is True

    path = setup_check.mark_setup_done(root, {"note": "ok"})
    assert path == setup_check.marker_path(root)
    assert os.path.isfile(path)
    payload = json.loads(open(path, encoding="utf-8").read())
    assert "completed_at" in payload
    assert payload["note"] == "ok"

    assert setup_check.is_first_run(root) is False
    assert _status(root)["first_run"] is False


def test_the_config_flag_alone_also_ends_the_first_run(tmp_path):
    """``setup.first_time_setup_completed`` survives a deleted state/ folder."""
    root = str(tmp_path)
    assert setup_check.is_first_run(root) is True
    assert setup_check.is_first_run(
        root, {"setup": {"first_time_setup_completed": True}}
    ) is False
    # The marker file was never written — the flag is enough.
    assert not os.path.exists(setup_check.marker_path(root))


def test_status_carries_the_explicit_flag(tmp_path):
    root = str(tmp_path)
    assert _status(root)["first_time_setup_completed"] is False
    setup_check.mark_setup_done(root)
    status = _status(root)
    assert status["first_run"] is False
    assert status["first_time_setup_completed"] is True


# ---------------------------------------------------------------------------
# runtime health (dashboard badge) — separate from the installation check
# ---------------------------------------------------------------------------
def test_runtime_health_online_costs_one_waha_ping():
    probed = []

    def engine():
        probed.append("docker")
        return True

    health = setup_check.runtime_health(
        {"whatsapp_api": {"provider": "waha", "base_url": "http://localhost:3111"}},
        waha=lambda: True,
        docker_engine=engine,
    )
    assert health["online"] is True
    assert health["base_url"] == "http://localhost:3111"
    # A healthy machine never pays for the slow Docker probe.
    assert probed == []


def test_runtime_health_offline_names_the_gap():
    down = setup_check.runtime_health(
        {"whatsapp_api": {"provider": "waha"}},
        waha=lambda: False, docker_engine=lambda: False,
    )
    assert down["online"] is False
    assert down["docker"] is False
    assert down["error"] == "Docker engine is not running"

    container_down = setup_check.runtime_health(
        {"whatsapp_api": {"provider": "waha"}},
        waha=lambda: False, docker_engine=lambda: True,
    )
    assert container_down["online"] is False
    assert container_down["docker"] is True
    assert container_down["error"] == "WAHA is not answering"


def test_configured_api_answers_asks_the_configured_url_only(monkeypatch):
    """No port scanning: a WAHA on another port must not read "online"."""
    seen = {}

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["values"] = list(request.headers.values())
        return FakeResponse()

    monkeypatch.setattr(setup_check.urllib.request, "urlopen", fake_urlopen)
    assert setup_check.configured_api_answers("http://localhost:3111/", "k") is True
    assert seen["url"] == "http://localhost:3111/api/sessions"
    assert "k" in seen["values"]


def test_configured_api_answers_is_false_when_nothing_listens(monkeypatch):
    def refuse(request, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(setup_check.urllib.request, "urlopen", refuse)
    assert setup_check.configured_api_answers("http://localhost:9", "k") is False
    assert setup_check.configured_api_answers("", "k") is False


# ---------------------------------------------------------------------------
# "Start Engine"
# ---------------------------------------------------------------------------
def test_start_engine_starts_the_container():
    calls = []

    def run(args, timeout):
        calls.append(args)
        return 0, ""

    result = setup_check.start_engine(run=run)
    assert result["ok"] is True
    assert result["action"] == "container_started"
    assert calls[0][:2] == ["docker", "start"]
    assert calls[0][2] == setup_check.WAHA_CONTAINER


def test_start_engine_launches_docker_desktop_when_the_daemon_is_down(
    monkeypatch, tmp_path
):
    desktop = tmp_path / "Docker Desktop.exe"
    desktop.write_text("stub", encoding="utf-8")
    monkeypatch.setattr(setup_check, "docker_desktop_candidates",
                        lambda: [str(desktop)])
    opened = []

    def run(args, timeout):
        return 1, "error during connect: docker daemon is not running"

    result = setup_check.start_engine(
        run=run, opener=lambda path: opened.append(path) or True
    )
    assert result["action"] == "docker_desktop_started"
    assert result["ok"] is True
    assert opened == [str(desktop)]


def test_start_engine_reports_a_missing_container():
    def run(args, timeout):
        if args[1] == "start":
            return 1, "No such container: ordercart-waha"
        if args[1] == "info":
            return 0, "24.0"
        return 0, ""       # docker ps -a finds nothing

    result = setup_check.start_engine(run=run)
    assert result["ok"] is False
    assert result["action"] == "missing_container"
    assert "Run setup check" in result["error"]


# ---------------------------------------------------------------------------
# WebView2 bootstrap
# ---------------------------------------------------------------------------
def test_install_webview2_downloads_and_runs_the_bootstrapper(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(setup_check, "webview2_installed", lambda: True)

    def opener(url, path):
        calls.append(("download", url, path))
        open(path, "wb").close()

    def runner(args):
        calls.append(("run", list(args)))
        return 0

    assert setup_check.install_webview2(opener=opener, runner=runner) is True
    assert calls[0][0] == "download"
    assert calls[0][1] == setup_check.WEBVIEW2_DOWNLOAD
    assert calls[1][1] == [calls[0][2], "/silent", "/install"]
    # The temp installer is removed afterwards.
    assert not os.path.exists(calls[0][2])


def test_install_webview2_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(setup_check, "webview2_installed", lambda: False)

    def opener(url, path):
        raise OSError("no network")

    assert setup_check.install_webview2(opener=opener) is False


# ---------------------------------------------------------------------------
# running waha-setup.ps1
# ---------------------------------------------------------------------------
def test_setup_script_ships_in_the_repo():
    path = setup_check.setup_script_path(ROOT)
    assert path is not None
    assert path.replace("\\", "/").endswith("installer/waha-setup.ps1")


def test_launch_engine_setup_refuses_a_missing_script(monkeypatch):
    monkeypatch.setattr(setup_check, "setup_script_path", lambda root: None)
    result = setup_check.launch_engine_setup(ROOT)
    assert result["ok"] is False
    assert "waha-setup.ps1" in result["error"]


def test_launch_engine_setup_starts_powershell(monkeypatch):
    started = {}

    class FakePopen:
        def __init__(self, args, **kwargs):
            started["args"] = args
            started["kwargs"] = kwargs

    monkeypatch.setattr(setup_check.subprocess, "Popen", FakePopen)
    result = setup_check.launch_engine_setup(ROOT)

    assert result["ok"] is True
    args = started["args"]
    assert args[0] == "powershell"
    assert "-ExecutionPolicy" in args and "Bypass" in args
    assert "-InstallDocker" in args and "-Interactive" in args
    assert args[args.index("-AppDir") + 1] == ROOT


# ---------------------------------------------------------------------------
# the bridge
# ---------------------------------------------------------------------------
@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    api = Api()
    # These tests exercise the WAHA setup wizard / engine bridge; make the
    # provider explicit instead of relying on the product default.
    api.config.setdefault("whatsapp_api", {})["provider"] = "waha"
    return api


def test_api_get_setup_status_uses_the_module(api, monkeypatch):
    monkeypatch.setattr(setup_check, "environment_status", lambda root, cfg: {
        "first_run": True, "complete": False, "base_url": "x", "checks": []
    })
    assert api.get_setup_status()["first_run"] is True


def test_api_mark_setup_done_writes_the_marker(api, tmp_path):
    result = api.mark_setup_done()
    assert result["ok"] is True
    assert os.path.isfile(setup_check.marker_path(str(tmp_path)))


def test_api_mark_setup_done_reloads_a_config_rewritten_by_the_script(api, tmp_path):
    # waha-setup.ps1 writes the real port + API key while the app runs.
    (tmp_path / "config.yaml").write_text(
        "whatsapp_api:\n  base_url: http://localhost:3111\n  api_key: abc123\n",
        encoding="utf-8",
    )
    assert api.mark_setup_done()["ok"] is True
    assert api.config["whatsapp_api"]["base_url"] == "http://localhost:3111"
    assert api.config["whatsapp_api"]["api_key"] == "abc123"


def test_api_mark_setup_done_writes_the_config_flag(api, tmp_path):
    """The wizard flag must survive a deleted state/ folder (config.yaml)."""
    import frameflow_config

    (tmp_path / "config.yaml").write_text(
        "whatsapp_api:\n  base_url: http://localhost:3111\n  api_key: abc123\n",
        encoding="utf-8",
    )
    result = api.mark_setup_done()
    assert result["first_time_setup_completed"] is True

    cfg = frameflow_config.load_config(str(tmp_path / "config.yaml"))
    assert cfg["setup"]["first_time_setup_completed"] is True
    # The rest of the file is untouched.
    assert cfg["whatsapp_api"]["base_url"] == "http://localhost:3111"
    assert cfg["whatsapp_api"]["api_key"] == "abc123"

    # A later start reads the flag: no marker needed, no wizard.
    os.remove(setup_check.marker_path(str(tmp_path)))
    assert setup_check.is_first_run(str(tmp_path), cfg) is False


def test_api_runtime_health_uses_the_module(api, monkeypatch):
    monkeypatch.setattr(
        setup_check, "runtime_health",
        lambda cfg: {"online": False, "waha": False, "docker": False,
                     "base_url": "", "error": "Docker engine is not running"},
    )
    health = api.get_runtime_health()
    assert health["online"] is False
    assert health["error"] == "Docker engine is not running"


# ---------------------------------------------------------------------------
# neonize setup/runtime (the in-process transport has no Docker or WAHA)
# ---------------------------------------------------------------------------
def test_neonize_environment_skips_the_docker_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_check, "neonize_installed", lambda: True)
    status = setup_check.environment_status(
        str(tmp_path),
        {"whatsapp_api": {"provider": "neonize"}},
        webview2=lambda: True,
        internet=lambda: True,
    )
    checks = _by_key(status)
    assert status["complete"] is True
    assert status["provider"] == "neonize"
    assert set(checks) == {"webview2", "neonize", "internet"}
    assert checks["neonize"]["status"] == "ok"


def test_neonize_runtime_health_reads_the_linked_account(tmp_path):
    import sqlite3

    state = tmp_path / "state"
    state.mkdir()
    conn = sqlite3.connect(state / "wa_session.db")
    try:
        conn.execute(
            "CREATE TABLE accounts (account TEXT PRIMARY KEY, status TEXT, push_name TEXT)"
        )
        conn.execute(
            "INSERT INTO accounts VALUES ('hello', 'WORKING', 'Seller')"
        )
        conn.commit()
    finally:
        conn.close()

    health = setup_check.runtime_health(
        {"whatsapp_api": {"provider": "neonize"}}, state_dir=str(state)
    )
    assert health["online"] is True
    assert health["provider"] == "neonize"
    assert health["accounts"][0]["status"] == "WORKING"


def test_neonize_runtime_health_reports_an_unlinked_account(tmp_path):
    health = setup_check.runtime_health(
        {"whatsapp_api": {"provider": "neonize"}},
        state_dir=str(tmp_path / "state"),
    )
    assert health["online"] is False
    assert health["provider"] == "neonize"
    assert "scan the QR" in health["error"]



def test_api_start_engine_uses_the_module(api, monkeypatch):
    monkeypatch.setattr(
        setup_check, "start_engine",
        lambda: {"ok": True, "action": "container_started", "container": "ordercart-waha"},
    )
    assert api.start_engine()["action"] == "container_started"


def test_api_run_setup_install_reports_a_missing_script(api, monkeypatch):
    monkeypatch.setattr(setup_check, "setup_script_path", lambda root: None)
    result = api.run_setup_install()
    assert result["ok"] is False


def test_api_open_download_page_rejects_unknown(api):
    assert api.open_download_page("nope")["ok"] is False


def test_api_open_download_page_opens_docker(api, monkeypatch):
    opened = []
    import webbrowser

    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    result = api.open_download_page("docker")
    assert result["ok"] is True
    assert opened == [setup_check.DOCKER_DOWNLOAD]


# ---------------------------------------------------------------------------
# pre-window gate + packaging
# ---------------------------------------------------------------------------
def test_main_checks_webview2_before_creating_the_window():
    source = _read("main_web.py")
    main_src = source[source.index("def main() -> None:"):]
    assert main_src.index("webview2_installed") < main_src.index("webview.create_window")
    assert "ask_install_webview2" in main_src
    assert "show_webview2_error" in main_src


def test_both_specs_bundle_the_setup_script():
    plain = _read("OrderCart.spec")
    protected = _read("OrderCart_protected.spec")
    for spec in (plain, protected):
        assert "installer" in spec
        assert "waha-setup.ps1" in spec


def test_obfuscation_ships_the_setup_module_and_script():
    source = _read("tools/obfuscate_code.py")
    assert '"setup_check.py"' in source
    assert "waha-setup.ps1" in source


def test_build_scripts_strip_runtime_data_from_the_bundle():
    # A test launch of dist\OrderCart writes config.yaml (WAHA api_key) and
    # data folders next to the exe; the installer copies that folder verbatim.
    for script in ("build.bat", "build_protected.bat"):
        text = _read(script)
        assert 'del /q "dist\\%APP_NAME%\\config.yaml"' in text
        assert "for %%d in (logs state assets review failed exports)" in text
        assert "is locked - close OrderCart.exe" in text


# ---------------------------------------------------------------------------
# the UI half (static)
# ---------------------------------------------------------------------------
def test_index_has_a_global_setup_overlay_outside_the_views():
    html = _read("ui/index.html")
    overlay = re.search(r'<div class="setup-overlay hidden" id="setup-overlay"', html)
    assert overlay is not None
    # It must sit outside .app / <main> — the views hide with display:none.
    assert html.index('id="setup-overlay"') > html.index("</main>")
    assert html.index('id="setup-overlay"') < html.index('<script src="app.js">')


def test_app_js_wires_the_wizard_and_marks_it_once():
    js = _read("ui/app.js")
    assert "maybeShowFirstRunSetup()" in js
    assert "first_run" in js and "complete" in js
    assert "mark_setup_done" in js
    assert "get_setup_status" in js
    assert "run_setup_install" in js


def test_every_way_out_of_the_wizard_writes_the_marker():
    """A stopped Docker engine must not make the popup return on every start.

    The marker used to be written only when all checks were green, so a PC
    with Docker installed but not running saw the wizard on every launch.
    Skip and the X now record it too, through the one ``dismissSetup`` path.
    """
    js = _read("ui/app.js")
    dismiss = js[js.index("function dismissSetup("):]
    dismiss = dismiss[:dismiss.index("\nfunction ")]
    assert "mark_setup_done" in dismiss

    for wiring in (
        'skip.addEventListener("click", () => dismissSetup(',
        'close.addEventListener("click", () => dismissSetup(',
    ):
        assert wiring in js

    # The old behaviour logged "offered again next time" — that must be gone.
    assert "offered again next time" not in js


def test_settings_can_reopen_the_setup_check():
    """The wizard is once-only, so Settings needs a way back to it."""
    html = _read("ui/index.html")
    js = _read("ui/app.js")
    assert 'id="btn-setup-rerun"' in html
    assert '$("btn-setup-rerun")' in js
    assert "openSetupManually()" in js
    # A manual open must not auto-close the checklist under the seller's eyes.
    assert "setupOpenedManually" in js


def test_the_once_only_flag_lives_in_localstorage_and_config():
    """A normal start must answer "seen it" without probing Docker / WAHA."""
    js = _read("ui/app.js")
    assert 'const SETUP_FLAG_KEY = "ordercart.firstTimeSetupCompleted"' in js
    assert "setupDoneLocally()" in js
    assert "rememberSetupDone()" in js
    assert "first_time_setup_completed" in js

    # The early return comes *before* the bridge probe.
    body = js[js.index("async function maybeShowFirstRunSetup()"):]
    body = body[:body.index("\n}\n")]
    assert body.index("setupDoneLocally()") < body.index("get_setup_status")


def test_dashboard_shows_a_runtime_badge_instead_of_the_wizard():
    """An unlinked WhatsApp account on a later start is a badge, not the popup."""
    html = _read("ui/index.html")
    js = _read("ui/app.js")
    css = _read("ui/style.css")

    assert 'id="runtime-badge"' in html
    assert "WhatsApp not linked" in html
    assert 'id="btn-runtime-start"' in html
    assert 'id="btn-runtime-reconnect"' in html

    assert "get_runtime_health" in js
    assert "start_engine" in js
    assert "shortRuntimeError" in js
    assert ".runtime-badge" in css

    # The offline path must not raise the red banner with the raw socket error.
    conn = js[js.index("async function checkConnection("):]
    conn = conn[:conn.index("\n}\n")]
    assert "showBanner(" not in conn
    assert "renderRuntimeBadge(" in conn
    assert "10061" in js


def test_style_css_has_the_setup_panel():
    css = _read("ui/style.css")
    assert ".setup-overlay" in css
    assert ".setup-panel" in css
    assert ".setup-checks li.ok" in css
