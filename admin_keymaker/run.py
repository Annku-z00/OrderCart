"""Entry script for the PyInstaller build of KeyMaker.

PyInstaller needs a *script*, not a package: ``app.py`` uses a relative import
(``from .store import …``), so the bundle is started from here instead and the
project root is put on ``sys.path`` for the from-source case.
"""

from __future__ import annotations

import os
import sys

if not getattr(sys, "frozen", False):
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)

from admin_keymaker.app import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
