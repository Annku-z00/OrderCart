"""Core orchestration package (batch processing loop).

The names below live in :mod:`core.orchestrator`, which pulls in the WhatsApp
client and ``requests``.  Importing the package must stay cheap (the desktop
window imports ``core.control`` for :class:`RunControl` before it draws), so
the re-exports are loaded lazily on first attribute access — PEP 562 module
``__getattr__``.  ``from core import Orchestrator`` and
``from core.orchestrator import Orchestrator`` keep working exactly as before.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "Orchestrator",
    "ProcessResult",
    "RunSummary",
    "RunControl",
    "STATUS_OK",
    "STATUS_TRUNC",
    "STATUS_FALLBACK_NAME",
    "STATUS_FALLBACK_ADDRESS",
    "STATUS_FAILED",
    "STATUS_MISSING",
    "STATUS_NO_IMAGE",
    "STATUS_SKIPPED",
    "STATUS_REVIEW",
]


def __getattr__(name: str) -> Any:
    """Import ``core.orchestrator`` only when one of its names is requested."""
    if name in __all__:
        from core import orchestrator

        value = getattr(orchestrator, name)
        globals()[name] = value  # cache for the next lookup
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
