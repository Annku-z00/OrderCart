"""
tests/test_plain_spec_deps.py
=============================

The **plain** PyInstaller spec (``OrderCart.spec``, used by ``build.bat`` and
the legacy installer) must bundle the same WhatsApp runtime as the protected
spec.  A plain build used to fail with

    ModuleNotFoundError: cryptography

when a neonize session was created, because the spec excluded ``cryptography``
and never collected ``neonize`` / ``cryptography`` (their import edges are
invisible to PyInstaller's static analysis).

These tests are **static**: the spec is parsed, never executed.
"""

from __future__ import annotations

import ast
import importlib.metadata
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(name: str) -> str:
    with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
        return fh.read()


def _analysis_call(source: str) -> ast.Call:
    """Return the ``Analysis(...)`` call node from a parsed spec."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Analysis":
            return node
    raise AssertionError("no Analysis(...) call found in the spec")


def _keyword(call: ast.Call, name: str) -> ast.keyword:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword
    raise AssertionError(f"Analysis(...) has no {name}= keyword")


# ---------------------------------------------------------------------------
# P1 - the excludes list no longer drops cryptography
# ---------------------------------------------------------------------------
def test_cryptography_is_not_excluded_but_crypto_neighbours_stay():
    call = _analysis_call(_read("OrderCart.spec"))
    excludes = ast.literal_eval(_keyword(call, "excludes").value)

    assert "cryptography" not in excludes
    # The rest of the crypto excludes are unchanged.
    assert "bcrypt" in excludes
    assert "nacl" in excludes


# ---------------------------------------------------------------------------
# P2 - both packages are collected and wired into the build
# ---------------------------------------------------------------------------
def test_the_plain_spec_collects_neonize_and_cryptography():
    source = _read("OrderCart.spec")

    assert "from PyInstaller.utils.hooks import collect_all" in source
    assert "collect_all('neonize')" in source
    assert "collect_all('cryptography')" in source

    # The collected binaries / datas / hidden imports are merged into the
    # Analysis(...) call rather than thrown away.
    call = _analysis_call(source)
    assert _keyword(call, "binaries").value.id == "extra_binaries"
    for keyword_name, extra_name in (
        ("datas", "extra_datas"),
        ("hiddenimports", "extra_hiddenimports"),
    ):
        value = _keyword(call, keyword_name).value
        assert isinstance(value, ast.BinOp), keyword_name
        assert isinstance(value.op, ast.Add), keyword_name
        assert isinstance(value.right, ast.Name), keyword_name
        assert value.right.id == extra_name, keyword_name


# ---------------------------------------------------------------------------
# P3 - drift guard: both specs collect the two packages
# ---------------------------------------------------------------------------
def test_both_specs_collect_neonize_and_cryptography():
    for name in ("OrderCart.spec", "OrderCart_protected.spec"):
        source = _read(name)
        assert "collect_all('neonize')" in source, name
        assert "collect_all('cryptography')" in source, name


# ---------------------------------------------------------------------------
# P4 - drift guard: the requirements pin matches the installed package
# ---------------------------------------------------------------------------
def test_requirements_pins_the_installed_cryptography():
    match = re.search(
        r"^\s*cryptography\s*==\s*(\S+)\s*$",
        _read("requirements.txt"),
        re.MULTILINE,
    )
    assert match is not None, "requirements.txt does not pin cryptography with =="
    pinned = match.group(1)

    try:
        installed = importlib.metadata.version("cryptography")
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("cryptography is not installed in this environment")

    assert pinned == installed
