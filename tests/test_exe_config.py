"""
tests/test_exe_config.py
========================

The built ``OrderCart.exe`` must ship a sidecar ``OrderCart.exe.config``.

pythonnet drives the .NET Framework, which refuses to load ``Python.Runtime.dll``
when the folder is treated as an Internet/untrusted zone - the .NET exception
for that is wrapped into a bare *"Failed to resolve
Python.Runtime.Loader.Initialize"*, so the window never opens.  A portable ZIP
that was downloaded and then extracted carries that zone, so every portable
build died at start-up until ``loadFromRemoteSources`` was enabled.

The switch is only honoured from the config file **beside the executable**,
never from ``_internal\\``, so the build scripts have to copy it there.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "OrderCart.exe.config"


def test_config_file_exists() -> None:
    assert CONFIG.is_file(), "OrderCart.exe.config is missing from the repo root"


def test_config_enables_load_from_remote_sources() -> None:
    data = CONFIG.read_bytes()
    # The file is repo-owned; reject DTD/entity tricks before parsing anyway.
    assert b"<!DOCTYPE" not in data and b"<!ENTITY" not in data
    root = ET.fromstring(data)
    switch = root.find("./runtime/loadFromRemoteSources")
    assert switch is not None, "loadFromRemoteSources is not configured"
    assert switch.get("enabled", "").lower() == "true"


def test_build_scripts_copy_the_config_next_to_the_exe() -> None:
    for script in ("build.bat", "build_protected.bat"):
        text = (ROOT / script).read_text(encoding="utf-8", errors="replace")
        assert "%APP_NAME%.exe.config" in text, (
            f"{script} does not copy OrderCart.exe.config into dist\\OrderCart\\"
        )
        assert "dist\\%APP_NAME%\\" in text, (
            f"{script} does not target the folder beside the executable"
        )
