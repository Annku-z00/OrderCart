"""The release pipeline in ``build_pipeline/``.

Pins the promises the customer download depends on:

* one folder build (never ``--onefile``), UPX off, ``optimize=0`` (the spec
  documents that ``-OO`` breaks pycparser -> pythonnet -> pywebview);
* the front-end obfuscation keeps every bridge global Python calls by name and
  never renames globals;
* the archive is named the way the in-app updater looks for it, with one root
  folder and a ``SHA256SUMS.txt`` next to it;
* ``README.txt`` really carries the three customer steps;
* the two portability/anti-tamper modules ship obfuscated.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PIPELINE = ROOT / "build_pipeline"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def driver():
    return _load_module("ordercart_release_driver", PIPELINE / "build_release.py")


@pytest.fixture(scope="module")
def protector():
    return _load_module("ordercart_obfuscator_pipeline", ROOT / "tools" / "obfuscate_code.py")


# ---------------------------------------------------------------------------
# the pipeline itself
# ---------------------------------------------------------------------------
def test_the_pipeline_files_exist():
    assert (PIPELINE / "build_release.py").is_file()
    assert (PIPELINE / "build.ps1").is_file()
    assert (PIPELINE / "README.md").is_file()


def test_the_build_never_produces_a_onefile_exe():
    for name in ("build_release.py", "build.ps1"):
        text = (PIPELINE / name).read_text(encoding="utf-8")
        # Never passed as an argument to PyInstaller / Nuitka.
        assert '"--onefile"' not in text, name
        assert "'--onefile'" not in text, name
    assert "--onedir" in (PIPELINE / "README.md").read_text(encoding="utf-8")


def test_pyinstaller_keeps_a_folder_bundle_without_upx():
    spec = (ROOT / "OrderCart_protected.spec").read_text(encoding="utf-8")
    assert "upx=False" in spec
    assert "console=False" in spec
    # -OO strips pycparser's docstrings; the spec documents that failure mode.
    assert "optimize=0" in spec


def test_the_archive_name_is_the_one_the_updater_looks_for(driver):
    assert driver.archive_name("2.3.0") == "OrderCart_v2.3.0_Win64.zip"


def test_every_release_also_carries_the_legacy_asset_name(driver):
    """Installs older than 2.3.0 only accept an ``OrderCart_Portable_v*.zip``.

    Without that asset they see the release and can never install it ("The
    release has no OrderCart_Portable_v*.zip asset."), so the pipeline writes
    the same payload under the old root folder too.
    """
    assert driver.legacy_archive_name("2.3.0") == "OrderCart_Portable_v2.3.0.zip"
    assert driver.LEGACY_ROOT == "OrderCart_Portable"


def test_the_compat_archive_is_named_and_rooted_the_old_way(
    driver, tmp_path, monkeypatch
):
    import zipfile

    import updater

    release = tmp_path / "OrderCart"
    (release / "_internal").mkdir(parents=True)
    (release / "OrderCart.exe").write_bytes(b"MZ fake exe")
    (release / "_internal" / "guard.pyd").write_bytes(b"\x00" * 64)
    dist = tmp_path / "dist"
    dist.mkdir()
    monkeypatch.setattr(driver, "RELEASE", release)
    monkeypatch.setattr(driver, "DIST", dist)

    legacy = driver.write_legacy_archive("2.3.0")
    assert legacy.name == "OrderCart_Portable_v2.3.0.zip"
    with zipfile.ZipFile(legacy) as archive:
        names = set(archive.namelist())
    assert {name.split("/")[0] for name in names} == {"OrderCart_Portable"}
    assert "OrderCart_Portable/OrderCart.exe" in names

    # The built-in updater must recognise it as the update archive.
    assets = [{"name": legacy.name}]
    assert updater._release_asset(assets, zip_asset=True) is assets[0]

    sums = driver.write_checksums([legacy])
    text = sums.read_text(encoding="utf-8")
    assert "OrderCart_Portable_v2.3.0.zip" in text
    assert driver._sha256(legacy) in text


def test_the_built_in_updater_accepts_both_release_names():
    import updater

    assets = [
        {"name": "OrderCart_v2.3.0_Win64.zip"},
        {"name": "SHA256SUMS.txt"},
    ]
    assert updater._release_asset(assets, zip_asset=True)["name"] == (
        "OrderCart_v2.3.0_Win64.zip"
    )
    legacy = [{"name": "OrderCart_Portable_v2.2.0.zip"}]
    assert updater._release_asset(legacy, zip_asset=True)["name"] == (
        "OrderCart_Portable_v2.2.0.zip"
    )


def test_readme_and_manifest_are_app_owned():
    import updater

    assert "README.txt" in updater.APP_OWNED_NAMES
    assert "asset_manifest.json" in updater.APP_OWNED_NAMES


def test_release_metadata_is_explicitly_reinstalled_by_the_apply_script():
    import updater

    assert set(updater.METADATA_NAMES) == {
        "asset_manifest.json", "VERSION", "build_info.json",
    }
    assert all(name in updater.APP_OWNED_NAMES for name in updater.METADATA_NAMES)
    script = updater.apply_script_text()
    assert "$ReleaseMetadata = @" in script
    assert "foreach ($name in $ReleaseMetadata)" in script
    assert "@RELEASE_METADATA@" not in script


def test_the_assemble_step_writes_both_manifest_copies(driver, tmp_path):
    import integrity

    release = tmp_path / "OrderCart"
    release.mkdir()
    manifest = {
        "app": "OrderCart",
        "files": {"ui/app.js": "a" * 64},
        "critical": ["client_guard"],
    }

    written = driver._write_manifest_copies(release, manifest)

    assert written == release / integrity.MANIFEST_NAME
    fallback = release / "_internal" / integrity.MANIFEST_NAME
    assert fallback.is_file()
    assert fallback.read_text(encoding="utf-8") == written.read_text(encoding="utf-8")
    # Both copies describe app-root-relative paths, not _internal-relative ones.
    assert integrity.read_manifest_file(str(fallback))["files"] == manifest["files"]


def test_verify_checks_both_manifest_locations(driver):
    text = (PIPELINE / "build_release.py").read_text(encoding="utf-8")
    assert 'integrity.MANIFEST_NAME)' in text
    assert '"_internal" / integrity.MANIFEST_NAME' in text
    assert "both asset manifests are identical" in text
    assert '("_internal fallback", internal_manifest)' in text


def test_the_driver_reuses_the_proven_stages():
    text = (PIPELINE / "build_release.py").read_text(encoding="utf-8")
    assert "import build_portable as bp" in text
    assert "build_protected" in text
    assert "javascript-obfuscator@" in text


def test_build_ps1_refuses_pythonoptimize_and_calls_the_driver():
    text = (PIPELINE / "build.ps1").read_text(encoding="utf-8")
    assert "PYTHONOPTIMIZE" in text
    assert "build_pipeline\\build_release.py" in text
    assert "Library\\bin" in text


def test_the_new_modules_ship_obfuscated(protector):
    for module in ("app_paths.py", "integrity.py"):
        assert module in protector.APP_MODULES


# ---------------------------------------------------------------------------
# front-end hardening
# ---------------------------------------------------------------------------
def test_the_obfuscator_covers_every_requested_layer(driver):
    options = driver._obfuscator_options()
    values = dict(zip(options[::2], options[1::2]))

    assert values["--control-flow-flattening"] == "true"
    assert values["--string-array"] == "true"
    assert values["--string-array-encoding"] == "rc4"
    assert values["--self-defending"] == "true"
    assert values["--disable-console-output"] == "true"
    # Python pushes these into the page by name.
    assert values["--rename-globals"] == "false"


def test_every_bridge_global_main_web_pushes_is_guarded(driver):
    source = (ROOT / "main_web.py").read_text(encoding="utf-8")
    pushed = set(
        re.findall(r'self\._js\(\s*f?"\s*([A-Za-z_][A-Za-z0-9_]*)\(', source)
    )

    assert "appendLog" in pushed
    assert "updateStats" in pushed
    missing = sorted(pushed - set(driver.BRIDGE_GLOBALS))
    assert not missing, f"add these to BRIDGE_GLOBALS: {missing}"


def test_obfuscated_javascript_keeps_the_bridge_names(driver, tmp_path):
    target = tmp_path / "app.js"
    target.write_text(
        "function appendLog(t){return t}\nfunction updateStats(a,b,c){}\n",
        encoding="utf-8",
    )
    assert driver._missing_bridge_globals(target) == [
        name
        for name in driver.BRIDGE_GLOBALS
        if name not in {"appendLog", "updateStats"}
    ]


def test_the_frontend_check_pins_the_bridge(driver, tmp_path, monkeypatch):
    """index.html only loads the page; app.js is where the bridge lives."""
    ui = tmp_path / "ui"
    ui.mkdir()
    monkeypatch.setattr(driver, "PROTECTED", tmp_path)
    globals_js = "".join(f"function {name}(){{}}\n" for name in driver.BRIDGE_GLOBALS)
    (ui / "app.js").write_text(
        globals_js + "window.pywebview.api.get_orders();\n", encoding="utf-8"
    )
    (ui / "index.html").write_text(
        '<link rel="stylesheet" href="style.css">'
        '<script src="app.js"></script>',
        encoding="utf-8",
    )

    driver.validate_frontend()  # must not raise

    # A page that lost the bridge call would never receive a push from Python.
    (ui / "app.js").write_text(globals_js, encoding="utf-8")
    with pytest.raises(SystemExit):
        driver.validate_frontend()


def test_css_and_html_comments_are_stripped(driver):
    css = "/* banner */\nbody {\n  color: #fff; /* inline */\n}\n"
    cleaned = driver._strip_css_comments(css)
    assert "banner" not in cleaned
    assert "inline" not in cleaned
    assert "color: #fff;" in cleaned

    html = "<!-- dev note -->\n<div>cards</div>\n"
    assert "dev note" not in driver._strip_html_comments(html)
    assert "<div>cards</div>" in driver._strip_html_comments(html)
    conditional = "<!--[if IE]><p>x</p><![endif]-->"
    assert driver._strip_html_comments(conditional).startswith("<!--[if IE]>")


# ---------------------------------------------------------------------------
# assembly + audit helpers
# ---------------------------------------------------------------------------
def test_the_customer_readme_has_the_three_steps(driver, tmp_path):
    driver.write_readme(tmp_path, "2.3.0")
    # The customer README is written with CRLF: Notepad on an older Windows
    # build ignores LF-only files.
    text = (tmp_path / "README.txt").read_bytes().decode("utf-8")

    assert "OrderCart v2.3.0" in text
    assert "Extract the WHOLE" in text
    assert "double-click OrderCart.exe" in text
    assert "Do not move" in text
    assert "WebView2" in text
    assert "\r\n" in text


def test_critical_entries_are_the_security_units(driver, tmp_path):
    (tmp_path / "_internal").mkdir()
    for name in (
        "client_guard.cp312-win_amd64.pyd",
        "licence.cp312-win_amd64.pyd",
        "msguard.cp312-win_amd64.pyd",
        "updater.cp312-win_amd64.pyd",
        "integrity.cp312-win_amd64.pyd",
        "ui",
    ):
        target = tmp_path / "_internal" / name
        if name == "ui":
            target.mkdir()
            (target / "app.js").write_text("x", encoding="utf-8")
        else:
            target.write_bytes(b"pyd")

    entries = driver._critical_entries(tmp_path)

    assert "_internal/client_guard.cp312-win_amd64.pyd" in entries
    assert "_internal/licence.cp312-win_amd64.pyd" in entries
    assert "_internal/msguard.cp312-win_amd64.pyd" in entries
    # A patched preflight or update verifier is the first thing to target.
    assert "_internal/updater.cp312-win_amd64.pyd" in entries
    assert "_internal/integrity.cp312-win_amd64.pyd" in entries
    assert "_internal/ui/app.js" not in entries


def test_the_text_scan_ignores_ordinary_files(driver, tmp_path, monkeypatch):
    monkeypatch.setattr(driver, "RELEASE", tmp_path)
    (tmp_path / "config.example.yaml").write_text("api_key: ''\n", encoding="utf-8")

    problems = driver._scan_text(tmp_path)

    assert problems == []


def test_a_dependency_ca_bundle_is_not_key_material(driver, tmp_path):
    (tmp_path / "_internal" / "certifi").mkdir(parents=True)
    (tmp_path / "_internal" / "certifi" / "cacert.pem").write_text("ca", encoding="utf-8")
    (tmp_path / "private.pem").write_text("key", encoding="utf-8")

    problems = driver._key_material(tmp_path, {"main_web"})

    assert problems == ["key material in the package: private.pem"]


def test_the_text_scan_finds_a_developer_path(driver, tmp_path):
    (tmp_path / "README.txt").write_text(
        r"see c:\Users\rames\Downloads\example pic.jpg", encoding="utf-8"
    )

    problems = driver._scan_text(tmp_path)

    assert problems and "developer path" in problems[0]


# ---------------------------------------------------------------------------
# repository hygiene
# ---------------------------------------------------------------------------
def test_gitignore_covers_the_release_outputs():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("build/", "build_protected/", "dist/", "*.zip", "*.spec", "data/"):
        assert pattern in text, pattern
    # The two specs the pipeline builds from are tracked on purpose.
    assert "!OrderCart.spec" in text
    assert "!OrderCart_protected.spec" in text


def test_no_developer_path_is_left_in_the_customer_defaults():
    text = (ROOT / "config.example.yaml").read_text(encoding="utf-8").lower()
    assert "c:\\users" not in text
    assert "example pic" not in text


# ---------------------------------------------------------------------------
# the shipped self-test
# ---------------------------------------------------------------------------
def test_the_self_test_passes_from_a_clean_folder(tmp_path, monkeypatch):
    import app_paths
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    app_paths.reset_cache()
    target = tmp_path / "selftest.json"

    code = main_web.run_self_test(str(target))

    assert code == 0
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    names = {entry["name"] for entry in payload["checks"]}
    assert {"data folder", "runtime folders", "config", "resume database",
            "bundled UI", "licence core", "asset manifest"} <= names


def test_the_self_test_fails_when_a_shipped_copy_loses_its_manifest(
    tmp_path, monkeypatch
):
    """``describe()`` alone used to turn a failed integrity verdict into green."""
    import app_paths
    import integrity
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    monkeypatch.setattr(app_paths, "is_frozen", lambda: True)
    monkeypatch.setattr(integrity, "debugger_present", lambda: False)
    app_paths.reset_cache()

    # The first run creates the data folder and a config; the shipped copy's
    # manifest is deliberately absent.
    assert main_web.run_self_test(str(tmp_path / "selftest.json")) == 1
    payload = json.loads((tmp_path / "selftest.json").read_text(encoding="utf-8"))
    manifest = [
        entry for entry in payload["checks"] if entry["name"] == "asset manifest"
    ]
    assert manifest and manifest[0]["ok"] is False
    assert "missing" in manifest[0]["error"]


def test_the_self_test_reports_a_broken_ui(tmp_path, monkeypatch):
    import app_paths
    import main_web

    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    monkeypatch.setattr(main_web, "_ui_dir", lambda: str(tmp_path / "missing-ui"))
    app_paths.reset_cache()

    assert main_web.run_self_test(str(tmp_path / "selftest.json")) == 1
    payload = json.loads((tmp_path / "selftest.json").read_text(encoding="utf-8"))
    assert payload["ok"] is False
    broken = [entry for entry in payload["checks"] if not entry["ok"]]
    assert broken and broken[0]["name"] == "bundled UI"


# ---------------------------------------------------------------------------
# hardening: stray state, native coverage, debug escapes
# ---------------------------------------------------------------------------
class _TinyProtector:
    APP_MODULES = ["main_web.py"]
    APP_PACKAGES = ["core"]


def _audit_release(driver, tmp_path, monkeypatch):
    release = tmp_path / "OrderCart"
    internal = release / "_internal"
    internal.mkdir(parents=True)
    for name in ("OrderCart.exe", "OrderCart.exe.config", "config.example.yaml",
                 "README.txt", "asset_manifest.json", "VERSION"):
        (release / name).write_text("x", encoding="utf-8")
    (internal / "vcruntime140.dll").write_bytes(b"dll")
    (internal / "main_web.cp312-win_amd64.pyd").write_bytes(b"pyd")
    (internal / "core.cp312-win_amd64.pyd").write_bytes(b"pyd")
    for unit in ("updater", "client_guard", "licence", "msguard", "integrity"):
        (internal / f"{unit}.cp312-win_amd64.pyd").write_bytes(b"pyd")
    monkeypatch.setattr(driver, "RELEASE", release)
    return release, internal


def test_the_audit_rejects_stray_runtime_state(driver, tmp_path, monkeypatch):
    release, internal = _audit_release(driver, tmp_path, monkeypatch)
    (internal / "orders.db").write_bytes(b"db")
    (internal / "wa.db-wal").write_bytes(b"wal")
    (internal / "state").mkdir()
    (internal / "state" / "guard.bin").write_bytes(b"licence")

    problems = driver.audit(_TinyProtector(), allow_bytecode=False)

    joined = "\n".join(problems)
    assert "runtime state" in joined
    assert "orders.db" in joined
    assert "wa.db-wal" in joined
    assert "guard.bin" in joined


def test_the_audit_rejects_a_non_native_first_party_module(driver, tmp_path, monkeypatch):
    release, internal = _audit_release(driver, tmp_path, monkeypatch)
    (internal / "core.cp312-win_amd64.pyd").unlink()
    (internal / "core.pyc").write_bytes(b"bytecode")

    problems = driver.audit(_TinyProtector(), allow_bytecode=False)

    assert any("core*.pyd" in problem for problem in problems)


def test_the_production_build_refuses_bytecode_and_js_fallbacks():
    text = (PIPELINE / "build_release.py").read_text(encoding="utf-8")
    # --skip-native needs the explicit debug environment, and a unit Nuitka
    # could not compile stops the build instead of falling back to bytecode.
    assert "ORDERCART_ALLOW_SKIP_NATIVE" in text
    assert "refusing to ship a bytecode fallback" in text
    assert "harden_frontend(strict=not args.allow_js_fallback)" in text
    assert "javascript-obfuscator did not protect every UI script" in text


def test_the_build_script_verifies_both_archives_and_the_manifest():
    text = (PIPELINE / "build.ps1").read_text(encoding="utf-8")
    assert "OrderCart_Portable_v" in text
    assert "SHA256SUMS.txt" in text
    assert "asset_manifest.json" in text
    # The 2.2.0 -> 2.3.2 upgrade path needs the fallback copy too.
    assert "_internal\\asset_manifest.json" in text
    assert "ORDERCART_ALLOW_SKIP_NATIVE" in text


def test_the_publisher_rejects_state_and_key_material():
    text = (ROOT / "tools" / "publish_release.ps1").read_text(encoding="utf-8")
    for needle in (
        "guard\\.bin", "keys\\.local\\.json", "licenses\\.json", "admin_keymaker",
        "msguard_keys", "asset_manifest.json", "OrderCart_Portable_v",
        "_internal/asset_manifest.json",
    ):
        assert needle in text, needle


def test_the_publisher_probes_auth_with_an_actual_api_call():
    """`gh auth status` rejects tokens that can still create a release."""
    text = (ROOT / "tools" / "publish_release.ps1").read_text(encoding="utf-8")

    assert 'Invoke-GhProbe @("api", "user", "--jq", ".login")' in text
    assert 'Invoke-GhProbe @("auth", "status")' not in text
