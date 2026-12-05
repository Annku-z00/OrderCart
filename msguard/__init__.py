"""
msguard - Meesho Guard
======================

The shared core of the Meesho Order Management licence system: the pieces the
**customer app** and the **admin KeyMaker** must agree on, byte for byte.

Why a separate package
----------------------
OrderCart already ships ``licence/`` (Ed25519 over a signed JSON record) and
``keymaker/`` (the seller's side of it).  That system is frozen: its ledger is
read-only, its key is embedded in the app, and it cannot answer "which PC is
this key for?" without the seller editing ``clients.json`` by hand.  Meesho
Guard is the strict replacement asked for here, and it is deliberately *new*
code so nothing in ``licence/`` had to change:

============================  =============================================
``msguard/``                  the shared, dependency-free core (this package)
``client_guard/``             the customer-side lock, activation window, monitor
``admin_keymaker/``           the seller-side GUI that mints keys and publishes
============================  =============================================

Modules
-------
``rsa``        Pure-Python RSA-2048 (PKCS#1 v1.5 + SHA-256) sign / verify,
               PEM import and export, Miller-Rabin key generation.
``keyfmt``     The ``MSH-XXXX-XXXX-XXXX-XXXX`` licence-key format.
``hwid``       The strict ``PC_ID`` (a 64-character SHA-256 over CPU id,
               motherboard serial, disk serial and ``MachineGuid``).
``ledger``     The signed ``licenses.json`` document: build, sign, verify,
               look up.
``nettime``    Network time (an HTTP ``Date`` header) and clock-rollback
               detection.
``gitapi``     Commit a file to the ledger repository through the GitHub
               contents API - the admin tool never needs a git binary.
``secretbox``  DPAPI-backed encrypted storage for the activation record,
               with a portable fallback.

Nothing here imports a third-party package, and nothing imports ``tkinter``,
``requests`` or ``cv2``, so the customer app can gate its start-up on a
verification that costs milliseconds.
"""

from __future__ import annotations

#: The format version of everything this package writes.
SCHEMA_VERSION = 1

#: Human-facing name of the product this guard protects.
PRODUCT_NAME = "Meesho Order Management"

#: ``msguard`` is import-light on purpose: no submodules are imported here.
__all__ = ["SCHEMA_VERSION", "PRODUCT_NAME"]
