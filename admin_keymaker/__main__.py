"""``py -3.12 -m admin_keymaker`` -> the KeyMaker window."""

from __future__ import annotations

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main())
