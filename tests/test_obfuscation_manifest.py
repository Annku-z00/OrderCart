"""The obfuscation manifest must cover every first-party package.

``tools/obfuscate_code.py`` builds ``build_protected/`` - the tree
``OrderCart_protected.spec`` packages for the shipped installer - by walking
``APP_PACKAGES`` / ``APP_MODULES``.  A module missing from those lists is not
cosmetic: the builder silently skips it (``if not pkg_dir.is_dir(): continue``),
PyInstaller then resolves the same import from the plain source tree, and the
protected build ships it **readable** - docstrings, URLs and regexes intact.

That is exactly what happened to ``licence/``, the activation gate itself: the
protected bundle carried the licensing code as plain source while ``core/``,
``ocr/`` and the rest were stripped.  ``keymaker/`` is the opposite case - it
holds the seller's **private Ed25519 signing key**, so it must never be listed
and must never appear in ``build_protected/``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Set, Tuple

ROOT = Path(__file__).resolve().parents[1]

#: The packages whose code is shipped inside the exe.
FIRST_PARTY_PACKAGES = (
    "core",
    "extractor",
    "labels",
    "licence",
    "ocr",
    "output",
    "state",
    "whatsapp",
)


def _manifest() -> Tuple[Set[str], Set[str]]:
    """``(modules, packages)`` exactly as ``tools/obfuscate_code.py`` declares them.

    Parsed with :mod:`ast` instead of importing the tool, so the test needs no
    ``sys.path`` juggling and cannot be fooled by a hand-edited docstring.
    """
    source = (ROOT / "tools" / "obfuscate_code.py").read_text(encoding="utf-8")
    found: dict = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in ("APP_MODULES", "APP_PACKAGES"):
                found[target.id] = set(ast.literal_eval(node.value))
    return found.get("APP_MODULES", set()), found.get("APP_PACKAGES", set())


def _first_party_imports() -> Set[str]:
    """Top-level names imported by ``main_web.py`` that live in this repo."""
    tree = ast.parse((ROOT / "main_web.py").read_text(encoding="utf-8"))
    names: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    local = set()
    for name in names:
        if (ROOT / f"{name}.py").is_file() or (ROOT / name / "__init__.py").is_file():
            local.add(name)
    return local


def test_the_licence_package_is_obfuscated():
    """The activation gate must not travel as readable source."""
    _, packages = _manifest()
    assert "licence" in packages


def test_every_first_party_package_shipped_in_the_exe_is_obfuscated():
    _, packages = _manifest()
    for name in FIRST_PARTY_PACKAGES:
        assert (ROOT / name / "__init__.py").is_file(), f"missing package: {name}"
        assert name in packages, f"{name}/ would ship unobfuscated"


def test_the_sellers_signing_tool_never_ships():
    """``keymaker/`` carries the private key - never obfuscate, never bundle."""
    modules, packages = _manifest()
    assert "keymaker" not in packages
    assert "keymaker" not in modules
    assert "keymaker.py" not in modules


def test_every_first_party_import_of_the_entry_point_is_covered():
    """A new package imported by ``main_web.py`` must be added to the manifest."""
    modules, packages = _manifest()
    covered = packages | {Path(m).stem for m in modules}
    missing = _first_party_imports() - covered
    assert not missing, f"not in the obfuscation manifest: {sorted(missing)}"


def test_every_listed_name_exists_on_disk():
    """A typo would be skipped in silence by the builder's ``is_dir()`` guard."""
    modules, packages = _manifest()
    for name in packages:
        assert (ROOT / name / "__init__.py").is_file(), f"APP_PACKAGES lists {name!r}"
    for name in modules:
        assert (ROOT / name).is_file(), f"APP_MODULES lists {name!r}"
