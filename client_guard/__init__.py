"""
client_guard - the customer-side licence lock
=============================================

The half of Meesho Guard that ships **inside the customer app**.  It answers one
question, cheaply and without trusting anything on the PC: *may this machine
run, for this key, today?*

============================  ==============================================
``store``     ``state/guard.bin`` - the activation record, sealed with
              :mod:`msguard.secretbox` (DPAPI / PC_ID-keyed).
``verifier``  ``Guard`` - signature, expiry, PC_ID binding and the online
              ledger check; returns a plain ``dict``, never raises.
``monitor``   ``GuardMonitor`` - a daemon thread that re-checks every 30
              minutes and tells the app when the answer changes.
``ui``        ``ActivationWindow`` - the dark tkinter activation dialog with
              *Copy PC ID* and *Activate*.
``pubkey``    The seller's RSA public key, embedded as a constant.
============================  ==============================================

Why a separate package from ``licence/``
----------------------------------------
``licence/`` is the older Ed25519 system and is frozen.  This one is strict
HWID-locked (a key belongs to one ``PC_ID``, enforced by the seller's own signed
row), and its activation record cannot be copied between machines.  Both can
live in the app while the old one is retired.

Import cost: nothing here imports ``requests``, ``cv2``, ``reportlab`` or
``tkinter`` at module level - the app's start-up stays lazy (see
``tests/test_startup_lazy_imports.py``).
"""

from __future__ import annotations

#: Bumped when the sealed record layout changes incompatibly.
GUARD_VERSION = 1

__all__ = [
    "GUARD_VERSION",
    "Guard",
    "GuardMonitor",
    "GuardStore",
    "ActivationWindow",
    "prompt_activation",
]

#: ``name -> submodule`` - resolved on first access so importing the package
#: costs nothing (no ``tkinter``, no socket, no verifier until it is needed).
_SUBMODULES = {
    "Guard": "verifier",
    "GuardMonitor": "monitor",
    "GuardStore": "store",
    "ActivationWindow": "ui",
    "prompt_activation": "ui",
}


def __getattr__(name: str) -> object:
    """Lazy re-export (``client_guard.Guard`` works without eager imports)."""
    module_name = _SUBMODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module = import_module(f"{__name__}.{module_name}")
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list:
    return sorted(set(__all__) | set(globals()))

