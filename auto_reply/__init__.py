"""Auto-reply brain for the dedicated business WhatsApp number.

See ``auto_reply/README.md`` before changing anything here.  The package is
deliberately split into small, injectable pieces so the decision logic can be
tested without a phone, a socket, or an OCR call.

Public surface
--------------
* :class:`AutoReplySettings` — the persisted configuration.
* :class:`AutoReplyService` — the runtime object wired to a neonize session.
"""

from .settings import AutoReplySettings
from .service import AutoReplyService

__all__ = ["AutoReplySettings", "AutoReplyService"]
