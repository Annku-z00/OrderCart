"""PyInstaller entry point for the protected OrderCart bundle.

This file contains no application logic - it only loads the compiled
``main_web`` extension module from ``build_protected/`` and calls ``main()``.
Everything else ships as native ``.pyd`` or bytecode-only ``.pyc``.
"""
import sys

from main_web import main

if __name__ == "__main__":
    sys.exit(main())
