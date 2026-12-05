# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for protected OrderCart distribution build.

Builds from `build_protected/` where:
- Docstrings and comments are stripped
- Sensitive strings and regexes are encrypted
- UI JavaScript is minified

IMPORTANT - the bundle MUST be built with ``optimize=0`` (never ``-OO`` /
``--optimize 2``).  ``-OO`` strips *every* docstring, including those in
third-party packages, and ``pycparser`` builds its C grammar from the
docstrings of its ``p_*`` methods (via its ``@template`` decorator).  With the
docstrings gone ``pycparser.CParser()`` raises ``YaccError: Unable to build
parser`` the moment ``cffi`` -> ``clr_loader`` -> ``pythonnet`` (``clr``) is
imported, which is exactly what pywebview's Windows ``winforms`` backend does
on startup:

    Failed to create a .NET runtime (coreclr) ... YaccError: Unable to build parser

Docstring stripping for the app's *own* modules is already handled at the
source level by ``tools/obfuscate_code.py``, so ``-OO`` buys nothing and only
breaks the runtime.
"""

import sys
import os
import glob
import sysconfig

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_dynamic_libs

sys.setrecursionlimit(sys.getrecursionlimit() * 10)

# --- Anaconda native dependencies ---------------------------------------------
# Anaconda keeps libexpat.dll, liblzma.dll, ffi.dll, zstd.dll, tcl/tk ... in
# ``<conda>\Library\bin``.  PyInstaller resolves a .pyd's DLL imports through
# PATH, so that folder MUST be on PATH while the build runs.  Without it
# ``pyexpat.pyd`` is bundled *without* ``libexpat.dll`` and the app dies at
# startup with
#     ImportError: DLL load failed while importing pyexpat
# ``build.bat`` puts the folder on PATH, but the spec has to be self-contained:
# a one-line ``set "PATH=%PY_ROOT%;..."`` in a shell expands ``%PY_ROOT%``
# *before* the ``set`` executes, so the folder silently never gets added.
_conda_root = sysconfig.get_config_var('prefix') or ''
for _extra in (
    os.path.join(_conda_root, 'Library', 'bin'),
    os.path.join(_conda_root, 'Library', 'mingw-w64', 'bin'),
    os.path.join(_conda_root, 'DLLs'),
):
    if os.path.isdir(_extra):
        os.environ['PATH'] = _extra + os.pathsep + os.environ.get('PATH', '')

src_dir = os.path.abspath('build_protected')
_entry_dir = os.path.abspath('build_protected_entry')
entry_script = os.path.join(_entry_dir, 'bootstrap.py')

if not os.path.isdir(src_dir):
    raise SystemExit('build_protected/ is missing - run the protection pass first')
if not os.path.isfile(entry_script):
    raise SystemExit('build_protected_entry/bootstrap.py is missing')

# Collect all native .pyd binary extensions from build_protected
extra_binaries = []
for pyd_path in glob.glob(os.path.join(src_dir, '**', '*.pyd'), recursive=True):
    rel_dir = os.path.relpath(os.path.dirname(pyd_path), src_dir)
    target_dir = '.' if rel_dir == '.' else rel_dir
    extra_binaries.append((pyd_path, target_dir))

# Bytecode-only modules: the protected tree carries no .py source at all, so
# every remaining first-party module ships as a .pyc data file.
_pyc_datas = []
for pyc in glob.glob(os.path.join(src_dir, '**', '*.pyc'), recursive=True):
    rel_dir = os.path.relpath(os.path.dirname(pyc), src_dir)
    _pyc_datas.append((pyc, '.' if rel_dir == '.' else rel_dir))

_support_datas = []
# Support files are copied *beside* the exe by tools/build_portable.py; putting
# them in the bundle as well only leaves a second, confusing copy inside
# _internal\ (and the app reads ROOT/build_info.json, never this one).

# --- pythonnet / clr_loader -------------------------------------------------
# pywebview's Windows backend is pythonnet, which boots the .NET runtime
# through the native ``ClrLoader.dll`` shipped inside ``clr_loader``.  The
# plain build gets that DLL from PyInstaller's contrib hook
# ``hook-clr_loader.py``; in the protected tree the import graph changes
# enough that the hook never fires, so the bundle starts and dies with
#     RuntimeError: Failed to resolve Python.Runtime.Loader.Initialize
# Collecting the DLLs and the package data explicitly makes the protected
# bundle behave exactly like the plain one.
extra_binaries += collect_dynamic_libs('clr_loader')
extra_binaries += collect_dynamic_libs('pythonnet')
extra_datas = collect_data_files('pythonnet')

# --- certifi CA bundle -------------------------------------------------------
# Every HTTPS call the app makes (Google Lens OCR, the WAHA REST API, the
# licence ledger, the update check) goes through requests/urllib, which trust
# certifi's bundle.  Without the PEM the portable app cannot verify a single
# certificate on a clean PC.
extra_datas += collect_data_files('certifi')

# --- neonize (the in-process WhatsApp transport) -----------------------------
# neonize ships a ~17 MB native Windows .dll (neonize-windows-amd64.dll) and a
# large generated protobuf tree.  PyInstaller's static analysis cannot see the
# import inside the protected ``whatsapp`` .pyd, so the package, every
# submodule, its data files and the native .dll are collected explicitly.
# Without this the portable app starts and dies with
#     ModuleNotFoundError: No module named 'neonize'
# (``--collect-all`` is a makespec-only flag and is rejected when a ``.spec``
# file is given, so this is the equivalent inside the spec.)
_neonize_datas, _neonize_binaries, _neonize_hidden = collect_all('neonize')
extra_binaries += _neonize_binaries
extra_datas += _neonize_datas
# neonize.utils.calc imports cryptography.hazmat.primitives at runtime (HKDF),
# and the protected whatsapp .pyd hides that edge from PyInstaller's static
# analysis.  Collect the package so the frozen bundle never dies with
# "No module named 'cryptography'" when a session is created or paired.
_cryptography_datas, _cryptography_binaries, _cryptography_hidden = collect_all('cryptography')
extra_binaries += _cryptography_binaries
extra_datas += _cryptography_datas
_neonize_hidden = list(_neonize_hidden) + list(_cryptography_hidden)

# --- Generated hidden-import manifest ----------------------------------------
# The native pass turns every first-party module into a .pyd, so PyInstaller's
# static analysis cannot see a single import of the application.  The build
# driver scans the source tree and writes the complete list here; without it
# the bundle opens and then dies on the first `import requests`.
_manifest_path = os.path.join(src_dir, 'build_imports.json')
_manifest_hidden = []
if os.path.isfile(_manifest_path):
    import json as _json
    with open(_manifest_path, 'r', encoding='utf-8') as _fh:
        _manifest_hidden = list(_json.load(_fh).get('hiddenimports') or [])
# Merge the neonize submodules collected above into the hidden-import list so
# PyInstaller bundles the whole package (its native .dll + protobuf tree).
_manifest_hidden = list(_manifest_hidden) + list(_neonize_hidden)

# --- App config beside the exe -----------------------------------------------
# The .NET Framework only reads <exe>.config from BESIDE the exe, never from
# _internal\.  Without `loadFromRemoteSources` pythonnet cannot load
# Python.Runtime.dll from an extracted/Internet-zone folder and the app dies
# with "Failed to resolve Python.Runtime.Loader.Initialize".
_app_config = os.path.join(src_dir, 'OrderCart.exe.config')
if not os.path.isfile(_app_config):
    _app_config = os.path.abspath('OrderCart.exe.config')

a = Analysis(
    [entry_script],
    pathex=[src_dir, _entry_dir],
    binaries=extra_binaries,
    datas=[
        (os.path.join(src_dir, 'ui'), 'ui'),
        (os.path.join(src_dir, 'installer', 'waha-setup.ps1'), 'installer'),
    ] + _pyc_datas + _support_datas + extra_datas,
    hiddenimports=[
        'webview',
        'webview.platforms.edgechromium',
        'PIL',
        'openpyxl',
        'labels.generator',
        'reportlab',
        'reportlab.graphics.barcode.code128',
        # Compiled extension modules: PyInstaller's static analysis cannot walk
        # into a .pyd, so every first-party module is listed explicitly.
        'main_web',
        'frameflow_config',
        'setup_check',
        'core',
        'core.control',
        'core.orchestrator',
        'ocr',
        'ocr.cache',
        'ocr.engine',
        'ocr.lens',
        'ocr.preprocess',
        'ocr.proto',
        'ocr.win_ocr',
        # Local-first Windows OCR.  The native ocr unit imports these lazily,
        # so the generated manifest and PyInstaller's static analysis both
        # need the explicit names; PyWinRT's hook adds the projection tables.
        'winrt',
        'winrt.runtime',
        'winrt.system',
        'winrt.windows.foundation',
        'winrt.windows.foundation.collections',
        'winrt.windows.globalization',
        'winrt.windows.graphics.imaging',
        'winrt.windows.media.ocr',
        'winrt.windows.storage',
        'winrt.windows.storage.streams',
        'extractor',
        'extractor.parser',
        'extractor.rules',
        'output',
        'output.corrections',
        'output.csv_writer',
        'output.writer',
        'state',
        'state.state',
        'whatsapp',
        'whatsapp.api_client',
        'labels',
        'licence',
        'licence.crypto',
        'licence.device',
        'licence.remote',
        'licence.store',
        'licence.verifier',
        'msguard',
        'msguard.gist',
        'msguard.gitapi',
        'msguard.hwid',
        'msguard.keyfmt',
        'msguard.ledger',
        'msguard.nettime',
        'msguard.rsa',
        'msguard.secretbox',
        'client_guard',
        'client_guard.monitor',
        'client_guard.pubkey',
        'client_guard.store',
        'client_guard.ui',
        'client_guard.verifier',
        # Imported lazily inside Api.auto_detect_api (keeps startup light), so
        # PyInstaller's static analysis cannot see it — must be listed here.
        'waha_discovery',
        # The .NET bridge: pythonnet loads clr_loader at runtime, so neither
        # is visible to PyInstaller's static analysis.
        'clr_loader',
        'clr_loader.netfx',
        'clr_loader.types',
        'clr_loader.ffi',
        'pythonnet',
        # pycparser builds its C grammar from the docstrings of its p_* methods
        # and writes lextab.py / yacctab.py at runtime - into a directory the
        # app may not be allowed to write to.
        'pycparser.lextab',
        'pycparser.yacctab',
    ] + _manifest_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'PyQt5', 'PyQt6', 'PySide2', 'PySide6', 'qtpy', 'gi',
        'pandas', 'pytz', 'dateutil',
        'matplotlib', 'scipy', 'pyarrow', 'numba', 'llvmlite', 'dask',
        'distributed', 'bokeh', 'xarray', 'tables', 'fsspec', 'cloudpickle',
        'lz4', 'pyarrow', 'sqlalchemy', 'zope.interface',
        'statsmodels', 'sklearn', 'sympy', 'skimage',
        'botocore', 'boto3', 's3fs', 'bcrypt', 'nacl',
        'zmq', 'paramiko', 'win32com', 'pythoncom', 'pywintypes',
        'IPython', 'jedi', 'sphinx', 'docutils', 'pytest', 'pygments',
        'mako', 'jinja2', 'ruamel.yaml', 'psutil', 'pygame',
        'tkinter.test',
        # Seller-side tooling must never be reachable from the bundle.
        'keymaker', 'admin_keymaker', 'msguard_keys', 'tools', 'tests',
    ],
    noarchive=False,
    # MUST stay 0.  -OO / --optimize 2 strips *all* docstrings - including
    # pycparser's - and pycparser builds its C grammar from the docstrings of
    # its p_* methods (the @template decorator).  Without them CParser() raises
    # "YaccError: Unable to build parser" as soon as cffi -> clr_loader ->
    # pythonnet (clr) is imported (pywebview's Windows winforms backend).
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='OrderCart',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX is not installed on this host.  Leaving it on just prints a warning
    # per binary and silently no-ops.
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[os.path.join(src_dir, 'app.ico')],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='OrderCart',
)

# PyInstaller will not place a data file beside the onedir exe from `datas`;
# the .NET Framework resolves <exe>.config strictly from the exe's own folder.
import shutil as _shutil
if os.path.isfile(_app_config):
    _target_dir = os.path.join(DISTPATH, 'OrderCart')
    os.makedirs(_target_dir, exist_ok=True)
    try:
        _shutil.copy2(_app_config, os.path.join(_target_dir, 'OrderCart.exe.config'))
        print('copied OrderCart.exe.config beside the exe')
    except OSError as _exc:  # the portable assembly copies it again
        print(f'could not pre-copy OrderCart.exe.config: {_exc}')

