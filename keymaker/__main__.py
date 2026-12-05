"""
keymaker/__main__.py
====================

``python -m keymaker`` entry point.  Kept to three lines so importing the
package never pulls in argparse, tkinter or anything heavy by itself.
"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
