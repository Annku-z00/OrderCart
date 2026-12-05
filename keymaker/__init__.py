"""
keymaker/__init__.py
====================

OrderCart KeyMaker - the seller-side licence and release tool.

This package is deliberately separate from the OrderCart app: it holds the
Ed25519 **private** key, the customer database and the release manifest, and
none of those may ever be bundled with the customer build.

Quick start
-----------
    py -3.12 -m keymaker init
    py -3.12 -m keymaker add-client "Priya Sharma" --contact 98765 43210
    py -3.12 -m keymaker list --expiring

The full workflow lives in ``keymaker/README.md``.
"""

from __future__ import annotations

__version__ = "1.0.0"

__all__ = ["__version__"]
