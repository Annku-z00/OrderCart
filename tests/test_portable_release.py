"""The shipped build must stay protected, clean and portable.

Pins the four properties the release pipeline depends on:

* ``config.example.yaml`` is a *customer* default file - no developer chat
  override, no personal output file, and the documented 4/4 worker budget with
  no artificial delay;
* a frozen build can never open DevTools, F12 / Ctrl+Shift+I or the right-click
  menu, and the old ``ORDERCART_DEV_MODE`` licence bypass is gone;
* ``tools/obfuscate_code.py`` really removes docstrings and debug logging and
  encrypts the literals it claims to protect;
* ``tools/build_portable.py`` only forgives dependency-owned Python files, so
  a leaked first-party ``.py`` fails the release audit.
"""

from __future__ import annotations

import hashlib
import importlib.util
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _protector():
    return _load_module("ordercart_obfuscator_test", ROOT / "tools" / "obfuscate_code.py")


def _driver():
    return _load_module("ordercart_build_test", ROOT / "tools" / "build_portable.py")


# ---------------------------------------------------------------------------
# sanitised defaults
# ---------------------------------------------------------------------------
def test_config_example_is_a_clean_customer_default():
    text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    config = yaml.safe_load(text)

    assert config["processing"]["chat_workers"] == 4
    assert config["processing"]["ocr_workers"] == 4
    assert config["processing"]["delay_between_chats"] == 0
    assert not str(config["output"].get("notepad_file") or "").strip()
    assert not (config["whatsapp_api"].get("chat_name_overrides") or {})

    lowered = text.lower()
    assert "jeetu" not in lowered
    assert "99999" not in lowered


def test_config_example_matches_the_runtime_worker_defaults():
    from frameflow_config import DEFAULTS

    config = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    for key in ("chat_workers", "ocr_workers", "delay_between_chats"):
        assert config["processing"][key] == DEFAULTS["processing"][key]


# ---------------------------------------------------------------------------
# DevTools / development licence bypass
# ---------------------------------------------------------------------------
def test_a_frozen_build_never_opens_devtools(monkeypatch):
    import main_web

    monkeypatch.setattr(main_web.sys, "frozen", True, raising=False)
    monkeypatch.setenv("ORDERCART_DEV", "1")
    monkeypatch.setenv("ORDERCART_DEV_MODE", "1")
    monkeypatch.delenv("ORDERCART_RELEASE", raising=False)

    assert main_web._devtools_enabled() is False
    # A customer must not be able to unlock the licence gate with an env var.
    assert main_web._is_development_build() is False


def test_a_source_run_can_still_open_devtools(monkeypatch):
    import main_web

    monkeypatch.setattr(main_web.sys, "frozen", False, raising=False)
    monkeypatch.setenv("ORDERCART_DEV", "1")
    assert main_web._devtools_enabled() is True

    monkeypatch.delenv("ORDERCART_DEV")
    assert main_web._devtools_enabled() is False


def test_the_window_binds_its_debug_flag_to_the_hardened_helper():
    source = (ROOT / "main_web.py").read_text(encoding="utf-8")
    assert "debug=_devtools_enabled()" in source
    assert "debug=bool(os.environ.get(\"ORDERCART_DEV\"))" not in source


# ---------------------------------------------------------------------------
# portable paths
# ---------------------------------------------------------------------------
def test_a_frozen_build_resolves_writable_data_next_to_the_exe(tmp_path, monkeypatch):
    """Move the folder anywhere: config/state/assets follow the executable."""
    import main_web

    exe = tmp_path / "Portable" / "OrderCart.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    meipass = tmp_path / "_internal"
    (meipass / "ui").mkdir(parents=True)

    monkeypatch.setattr(main_web.sys, "frozen", True, raising=False)
    monkeypatch.setattr(main_web.sys, "executable", str(exe))
    monkeypatch.setattr(main_web.sys, "_MEIPASS", str(meipass), raising=False)

    assert main_web._app_root() == str(exe.parent)
    # Read-only UI comes from the unpacked bundle; writable data never does.
    assert main_web._ui_dir() == str(meipass / "ui")
    assert str(meipass) != main_web._app_root()


# ---------------------------------------------------------------------------
# obfuscation
# ---------------------------------------------------------------------------
def test_obfuscation_strips_docs_debug_and_encrypts_literals():
    protector = _protector()
    source = (
        '"""module docstring"""\n'
        "import logging\n"
        "logger = logging.getLogger(__name__)\n"
        "\n"
        "def fetch():\n"
        '    """inner docstring"""\n'
        '    logger.debug("noise %s", 1)\n'
        '    return "https://lens.example/v1/crupload"\n'
    )

    protected = protector.obfuscate_python_source(source)

    assert '"""' not in protected
    assert "module docstring" not in protected
    assert "logger.debug" not in protected
    assert "lens.example" not in protected
    assert "def _d(" in protected

    namespace: dict = {}
    exec(compile(protected, "<protected>", "exec"), namespace)
    assert namespace["fetch"]() == "https://lens.example/v1/crupload"


def test_the_javascript_minifier_drops_navigation_and_keeps_code():
    protector = _protector()
    source = (
        "// banner comment\n"
        "/* second banner line */\n"
        'const endpoint = "https://example.test/x";\n'
        "\n"
        "function fetchIt() {\n"
        "  return endpoint; // trailing note\n"
        "}\n"
    )

    minified = protector.minify_javascript(source)

    assert "https://example.test/x" in minified
    assert "banner comment" not in minified
    assert "second banner line" not in minified
    # A trailing comment is left alone on purpose: cutting "//" anywhere is
    # what used to slice a regex literal in half.
    assert "return endpoint; // trailing note" in minified
    # Indentation and blank lines are gone.
    assert "  return endpoint;" not in minified
    assert minified.count("\n") < source.count("\n")


def test_the_javascript_minifier_does_not_cut_template_literals():
    protector = _protector()
    source = (
        "const markup = `\n"
        "  // this line is string content\n"
        "  <div>hi</div>\n"
        "`;\n"
    )

    minified = protector.minify_javascript(source)

    assert "// this line is string content" in minified
    assert "<div>hi</div>" in minified


# ---------------------------------------------------------------------------
# release audit
# ---------------------------------------------------------------------------
def test_the_release_audit_owns_first_party_paths_only():
    driver = _driver()
    first_party = {"core", "main_web", "ocr"}

    assert driver._is_first_party(Path("main_web.py"), first_party)
    assert driver._is_first_party(Path("_internal/main_web.py"), first_party)
    assert driver._is_first_party(Path("_internal/core/orchestrator.py"), first_party)

    # A dependency ships its loader as source; it must not fail the audit.
    assert not driver._is_first_party(Path("_internal/cv2/__init__.py"), first_party)
    assert not driver._is_first_party(
        Path("_internal/numpy/__init__.py"), first_party
    )


def test_the_portable_driver_requires_the_support_files():
    source = (ROOT / "tools" / "build_portable.py").read_text(encoding="utf-8")
    for required in (
        "OrderCart.exe.config",
        "config.example.yaml",
        "README-PORTABLE.txt",
        "_internal",
    ):
        assert required in source
    # No personal/default config may ever be shipped as runtime state.
    assert '"config.yaml"' in source


def test_the_portable_readme_exists_and_is_customer_facing():
    readme = (ROOT / "installer" / "README-PORTABLE.txt").read_text(encoding="utf-8")
    assert "OrderCart.exe" in readme
    assert "licence" in readme.lower()
    assert "config.yaml" in readme


def _fake_release(tmp_path, monkeypatch, driver):
    release = tmp_path / "OrderCart_Portable"
    internal = release / "_internal"
    internal.mkdir(parents=True)
    (release / "OrderCart.exe").write_bytes(b"")
    (release / "OrderCart.exe.config").write_text("<configuration/>", encoding="utf-8")
    (release / "config.example.yaml").write_text("processing: {}\n", encoding="utf-8")
    (release / "README-PORTABLE.txt").write_text("readme\n", encoding="utf-8")
    (internal / "updater.cp312-win_amd64.pyd").write_bytes(b"native")
    # Layer 4: the audit requires the signed asset manifest at the root and
    # inside _internal/ - a fake release must carry both, or every audit test
    # fails on the missing protection files instead of the one it tests.
    for target in (release, internal):
        (target / "asset_manifest.json").write_text(
            '{"app": "OrderCart", "files": {}}\n', encoding="utf-8"
        )
        (target / "asset_manifest.json.sig").write_text("c2ln\n", encoding="utf-8")
    monkeypatch.setattr(driver, "RELEASE", release)
    return release, internal


def test_the_audit_rejects_a_leaked_first_party_module(tmp_path, monkeypatch):
    driver = _driver()
    release, internal = _fake_release(tmp_path, monkeypatch, driver)
    leaked = internal / "core"
    leaked.mkdir()
    (leaked / "orchestrator.py").write_text("print('secret')\n", encoding="utf-8")

    problems = driver.audit_release(_protector())

    assert any("orchestrator.py" in problem for problem in problems)


def test_the_audit_forgives_a_dependency_loader(tmp_path, monkeypatch):
    driver = _driver()
    release, internal = _fake_release(tmp_path, monkeypatch, driver)
    cv2 = internal / "cv2"
    cv2.mkdir()
    (cv2 / "__init__.py").write_text("# loader\n", encoding="utf-8")

    assert driver.audit_release(_protector()) == []


# ---------------------------------------------------------------------------
# versioned release + release updater
# ---------------------------------------------------------------------------
def test_the_driver_reads_the_release_version_from_updater():
    import updater

    driver = _driver()

    assert driver.APP_VERSION == updater.APP_VERSION
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == updater.APP_VERSION
    assert driver.ARCHIVE.name == f"OrderCart_Portable_v{updater.APP_VERSION}.zip"
    assert driver.CHECKSUMS.name == "SHA256SUMS.txt"


def test_the_version_file_is_synced_from_app_version(tmp_path, monkeypatch):
    driver = _driver()
    monkeypatch.setattr(driver, "ROOT", tmp_path)
    (tmp_path / "VERSION").write_text("0.0.1\n", encoding="utf-8")

    driver.sync_version_file()

    assert (tmp_path / "VERSION").read_text(encoding="utf-8").strip() == (
        driver.APP_VERSION
    )


def test_the_archive_is_versioned_and_gets_a_sha256sums_file(tmp_path, monkeypatch):
    driver = _driver()
    _fake_release(tmp_path, monkeypatch, driver)
    archive = tmp_path / f"OrderCart_Portable_v{driver.APP_VERSION}.zip"
    checksums = tmp_path / "SHA256SUMS.txt"
    monkeypatch.setattr(driver, "ARCHIVE", archive)
    monkeypatch.setattr(driver, "CHECKSUMS", checksums)

    driver.write_archive()

    assert archive.is_file()
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert names
    assert all(name.startswith("OrderCart_Portable/") for name in names)

    line = checksums.read_text(encoding="utf-8").strip()
    digest, name = line.split("  ", 1)
    assert name == archive.name
    assert digest == hashlib.sha256(archive.read_bytes()).hexdigest()


def test_the_audit_requires_the_native_updater_module(tmp_path, monkeypatch):
    driver = _driver()
    release, internal = _fake_release(tmp_path, monkeypatch, driver)
    updater_pyd = internal / "updater.cp312-win_amd64.pyd"
    updater_pyd.unlink()

    problems = driver.audit_release(_protector())
    assert any("updater" in problem for problem in problems)

    # A --skip-native debug build ships bytecode instead; the audit follows.
    (internal / "updater.pyc").write_bytes(b"bytecode")
    assert not any(
        "updater" in problem
        for problem in driver.audit_release(_protector(), allow_bytecode=True)
    )


def test_the_updater_is_obfuscated_compiled_and_packaged():
    protector = _protector()
    driver_source = (ROOT / "tools" / "build_portable.py").read_text(encoding="utf-8")
    build_ps = (ROOT / "build_portable.ps1").read_text(encoding="utf-8")

    assert "updater.py" in protector.APP_MODULES
    assert "updater.APP_VERSION" in driver_source
    assert "updater.APP_VERSION" in build_ps
    assert "SHA256SUMS.txt" in build_ps
    assert "OrderCart_Portable_v" in build_ps

