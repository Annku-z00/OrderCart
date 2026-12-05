# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for OrderCart.

The shipped build is a ``--onedir --windowed`` bundle.  Anaconda environments
carry a lot of optional packages that pandas' PyInstaller hook eagerly pulls in
(dask, bokeh, xarray, numba, ...); they are not used by OrderCart and are
excluded below.  The higher recursion limit is the documented workaround for
PyInstaller's recursive import analysis in large environments.
"""

import sys

from PyInstaller.utils.hooks import collect_all

sys.setrecursionlimit(sys.getrecursionlimit() * 10)

# --- neonize / cryptography ---------------------------------------------------
# neonize is the in-process WhatsApp transport: a ~17 MB native Windows .dll
# plus a large generated protobuf tree.  PyInstaller's static analysis cannot
# see the lazy import inside whatsapp/neonize_client.py, and neonize.utils.calc
# imports cryptography.hazmat.primitives (HKDF) at runtime, so neither package
# is collected on its own: the built exe would die with
#     ModuleNotFoundError: No module named 'cryptography'
# the moment a session is created or paired.  OrderCart_protected.spec already
# collects both; mirror it here so the plain build behaves the same.
neonize_datas, neonize_binaries, neonize_hidden = collect_all('neonize')
cryptography_datas, cryptography_binaries, cryptography_hidden = collect_all('cryptography')

extra_binaries = neonize_binaries + cryptography_binaries
extra_datas = neonize_datas + cryptography_datas
extra_hiddenimports = list(neonize_hidden) + list(cryptography_hidden)

a = Analysis(
    ['main_web.py'],
    pathex=[],
    binaries=extra_binaries,
    datas=[('ui', 'ui'), ('installer/waha-setup.ps1', 'installer')] + extra_datas,
    hiddenimports=[
        'webview',
        'webview.platforms.edgechromium',
        'PIL',
        'openpyxl',
        'labels.generator',
        'reportlab',
        'reportlab.graphics.barcode.code128',
        # Local-first OCR.  The lazy import in ocr/engine.py and the PyWinRT
        # projection tables are invisible to a plain import graph; PyWinRT's
        # own PyInstaller hook collects the _table.pywinrt data files.
        'ocr.win_ocr',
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
        # Imported lazily inside Api.auto_detect_api (keeps startup light), so
        # PyInstaller's static analysis cannot see it — must be listed here.
        'waha_discovery',
        # The strict HWID licence gate is imported lazily too: `client_guard.ui`
        # inside Api.guard_startup_gate (the activation window) and
        # `msguard.hwid` inside Guard.pc_id.  Without these two the frozen build
        # would open the app but crash the first time it needed a PC ID.
        'client_guard.ui',
        'msguard.hwid',
    ] + extra_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # GUI toolkits that pywebview can optionally use; OrderCart uses
        # EdgeChromium, so none of the Qt bindings should be bundled.
        'PyQt5', 'PyQt6', 'PySide2', 'PySide6', 'qtpy', 'gi',
        # pandas is gone from the code base (openpyxl writes the Excel export)
        # — Anaconda's hooks still try to pull it and its calendar wheel in.
        'pandas', 'pytz', 'dateutil',
        # Optional scientific stack pulled in by Anaconda hooks.  numpy stays:
        # opencv-python needs it; matplotlib/scipy/etc. are never imported.
        'matplotlib', 'scipy', 'pyarrow', 'numba', 'llvmlite', 'dask',
        'distributed', 'bokeh', 'xarray', 'tables', 'fsspec', 'cloudpickle',
        'lz4', 'pyarrow', 'sqlalchemy', 'zope.interface',
        'statsmodels', 'sklearn', 'sympy', 'skimage',
        # Cloud / SSH extras that are not used at runtime.  cryptography is
        # deliberately NOT excluded: neonize's HKDF helper imports it (collected
        # above), so excluding it reintroduces the ModuleNotFoundError.
        'botocore', 'boto3', 's3fs', 'bcrypt', 'nacl',
        'zmq', 'paramiko', 'win32com', 'pythoncom', 'pywintypes',
        # Development / documentation packages.
        'IPython', 'jedi', 'sphinx', 'docutils', 'pytest', 'pygments',
        'mako', 'jinja2', 'ruamel.yaml', 'psutil', 'pygame',
        'tkinter.test',
    ],
    noarchive=False,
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
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['app.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='OrderCart',
)
