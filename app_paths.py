"""app_paths.py
==============

One place that answers *"where is the program?"* and *"where may it write?"*.

A shipped OrderCart is a **portable folder**: the customer extracts the ZIP
anywhere and double-clicks ``OrderCart.exe``.  Everything the app writes
(config, the resume database, the OCR cache, logs, exports, licence state) must
therefore live inside that folder - never in the source tree, never in the
user's home - and must still work when the folder cannot be written (a copy
started straight from a ZIP viewer, a locked USB stick, ``Program Files``).

Shipped build::

    OrderCart\\                       <- get_app_dir()   (read-only is fine)
        OrderCart.exe
        _internal\\                    <- bundled runtime + ui\\ (read-only)
        data\\                         <- get_data_dir()  (everything writable)
            config.yaml
            orders.csv
            logs\\  state\\  assets\\  review\\  failed\\  exports\\

* ``get_app_dir()``  - the folder that holds ``OrderCart.exe`` (or the project
  root when running from source).  Read-only is expected: ``VERSION``,
  ``build_info.json`` and ``_internal\\`` live there.
* ``get_data_dir()`` - the folder the app may write.  ``<app>\\data`` for a
  shipped build; the project root itself for a source checkout, so
  ``py main_web.py`` and the test suite keep the layout they always had.

When ``<app>\\data`` cannot be created or written (portable ZIP opened in place,
``Program Files``, read-only media) the folder falls back to
``%LOCALAPPDATA%\\OrderCart\\data`` and the app logs which one it used.  The
override ``ORDERCART_DATA_DIR`` wins over both - a test harness, a shared drive
or a support session can point the app at an explicit folder.

A shipped build also **migrates** the pre-``data/`` layout: an older portable
copy keeps ``logs\\``, ``state\\``, ``assets\\``, ``orders.csv`` and
``config.yaml`` next to the exe, and moving the exe to the new build must not
cost the customer their resume history (a full rescan) or their settings.  See
:func:`migrate_legacy_layout`.

The module is deliberately **stdlib-only and import-cheap**: ``main_web`` must
not pull ``requests`` / ``cv2`` / ``webview`` at import time (see
``tests/test_startup_lazy_imports.py``).
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from typing import Dict, List, Optional

#: Folder the shipped app writes into, next to ``OrderCart.exe``.
DATA_DIR_NAME = "data"

#: Environment override for the writable folder (tests, support, shared drives).
DATA_DIR_ENV = "ORDERCART_DATA_DIR"

#: Files an older portable copy left next to the exe; both are user state and
#: move into ``data/`` on the first start of the new build.  ``build_info.json``
#: and ``VERSION`` stay put: they describe the *build*, not the user.
_LEGACY_FILES = ("config.yaml", "orders.csv")

#: Folders an older portable copy left next to the exe.
_LEGACY_DIRS = ("logs", "state", "assets", "review", "failed", "exports")

#: Memoised answers; ``reset_cache()`` clears them (tests, and a frozen build
#: never changes folder while it runs).
_CACHE: Dict[str, str] = {}


def is_frozen() -> bool:
    """True inside a shipped build (PyInstaller / Nuitka standalone)."""
    return bool(getattr(sys, "frozen", False)) or bool(
        globals().get("__compiled__")
    )


def get_app_dir() -> str:
    """The folder holding ``OrderCart.exe`` (or the project root from source)."""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def get_bundle_dir(app_dir: Optional[str] = None) -> str:
    """The read-only resource folder (``_internal`` in a PyInstaller build).

    ``ui/``, ``installer/`` and the icon are unpacked there, so a resource that
    ships with the program is looked up in this folder first and next to the
    exe second.
    """
    for candidate in (getattr(sys, "_MEIPASS", None), app_dir, get_app_dir()):
        if candidate and os.path.isdir(str(candidate)):
            return str(candidate)
    return app_dir or get_app_dir()


def is_writable_dir(path: str) -> bool:
    """Can a new file be created in ``path``?  Creates the folder if needed."""
    try:
        os.makedirs(path, exist_ok=True)
        handle, probe = tempfile.mkstemp(prefix=".write_probe_", dir=path)
        os.close(handle)
        os.unlink(probe)
        return True
    except OSError:
        return False


def _fallback_data_dir() -> str:
    """``%LOCALAPPDATA%\\OrderCart\\data`` (``~/.ordercart/data`` elsewhere)."""
    base = (
        os.environ.get("LOCALAPPDATA")
        or os.environ.get("APPDATA")
        or os.path.join(os.path.expanduser("~"), ".ordercart")
    )
    return os.path.join(base, "OrderCart", DATA_DIR_NAME)


def get_data_dir(
    app_dir: Optional[str] = None,
    *,
    frozen: Optional[bool] = None,
) -> str:
    """The folder the app may write to (created on demand, never raises).

    Resolution order:
    1. ``ORDERCART_DATA_DIR`` when it is set and writable;
    2. ``<app>\\data`` for a shipped build (the portable folder);
    3. ``<app>`` itself for a source checkout (old behaviour, tests);
    4. ``%LOCALAPPDATA%\\OrderCart\\data`` when ``<app>`` is read-only.

    The answer is memoised per ``(app_dir, frozen)``; the folder is created
    here so every caller can write into it without a second ``makedirs``.
    """
    app = os.path.abspath(app_dir or get_app_dir())
    shipped = is_frozen() if frozen is None else bool(frozen)
    key = f"{app}|{int(shipped)}"
    cached = _CACHE.get(key)
    if cached:
        return cached

    override = str(os.environ.get(DATA_DIR_ENV) or "").strip()
    if override:
        candidate = os.path.abspath(override)
        if is_writable_dir(candidate):
            _CACHE[key] = candidate
            return candidate

    if shipped:
        preferred = os.path.join(app, DATA_DIR_NAME)
        if is_writable_dir(preferred):
            _CACHE[key] = preferred
            return preferred
        fallback = _fallback_data_dir()
        if is_writable_dir(fallback):
            _CACHE[key] = fallback
            return fallback
        # Nothing is writable (a locked-down machine): still answer a path, so
        # the caller fails on a single write instead of at import time.
        _CACHE[key] = fallback
        return fallback

    # Source checkout: the project folder *is* the data folder.  Never move an
    # existing checkout's files around.
    _CACHE[key] = app
    return app


def data_dir_is_portable(
    app_dir: Optional[str] = None,
    *,
    frozen: Optional[bool] = None,
) -> bool:
    """True when the writable folder sits inside the app folder (portable)."""
    app = os.path.abspath(app_dir or get_app_dir())
    data = os.path.abspath(get_data_dir(app, frozen=frozen))
    try:
        return os.path.commonpath([app, data]) == app
    except ValueError:  # different drives (the %LOCALAPPDATA% fallback)
        return False


def reset_cache() -> None:
    """Forget the memoised folders (tests and the first-run wizard use this)."""
    _CACHE.clear()


def _move(source: str, target: str) -> bool:
    """Move ``source`` to ``target``; copy+delete across drives.  Never raises."""
    if os.path.abspath(source) == os.path.abspath(target):
        return False
    if os.path.exists(target):
        return False
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.move(source, target)
        return True
    except OSError:
        try:
            if os.path.isdir(source):
                shutil.copytree(source, target)
                shutil.rmtree(source, ignore_errors=True)
            else:
                shutil.copy2(source, target)
                os.unlink(source)
            return True
        except OSError:
            return False


def migrate_legacy_layout(
    app_dir: Optional[str] = None,
    data_dir: Optional[str] = None,
) -> List[str]:
    """Move a pre-``data/`` portable layout into the data folder.

    An older build wrote ``logs/``, ``state/``, ``assets/``, ``review/``,
    ``failed/``, ``exports/``, ``orders.csv`` and ``config.yaml`` next to
    ``OrderCart.exe``.  The new build reads them from ``data/``, so on the
    first start they are moved - the resume state, the OCR cache and the
    seller's settings must survive an update.  A source checkout (data folder
    == app folder) is a no-op.

    Returns the names that were moved (for the log line).
    """
    app = os.path.abspath(app_dir or get_app_dir())
    data = os.path.abspath(data_dir or get_data_dir(app))
    if app == data:
        return []

    moved: List[str] = []
    for name in _LEGACY_DIRS:
        if _move(os.path.join(app, name), os.path.join(data, name)):
            moved.append(name + "/")
    for name in _LEGACY_FILES:
        if _move(os.path.join(app, name), os.path.join(data, name)):
            moved.append(name)
    return moved


__all__ = [
    "DATA_DIR_ENV",
    "DATA_DIR_NAME",
    "data_dir_is_portable",
    "get_app_dir",
    "get_bundle_dir",
    "get_data_dir",
    "is_frozen",
    "is_writable_dir",
    "migrate_legacy_layout",
    "reset_cache",
]
