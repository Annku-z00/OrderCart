"""
admin_keymaker/__init__.py
==========================

**KeyMaker** - the seller's licence desk (never shipped to a customer).

======================  ==================================================
``store``  ``AdminStore``: ``clients.json``, signing, self-check, publish
``app``    the dark tkinter window: issue / extend / revoke / rebind / publish
======================  ==================================================

Run from source::

    py -3.12 -m admin_keymaker

Build the standalone ``AdminKeyMaker.exe``::

    build_keymaker.bat

The signing key (``admin_keymaker/private.pem``) and the client list
(``admin_keymaker/clients.json``) are git-ignored: the private key is the whole
security model and the list holds the plain licence keys.
"""

from __future__ import annotations

from .store import AdminError, AdminStore

__all__ = ["AdminError", "AdminStore"]
