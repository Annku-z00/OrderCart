"""Decide whether a message shows an order id.

Two independent checks, both reusing the *frozen* backend (never reimplement
the extraction rules here):

* :meth:`text_has_id` — run the typed text through ``extractor.parser``;
* :meth:`image_has_id` — run the existing in-tree Google Lens OCR on one image
  (cached in ``assets/.ocr_cache``) and feed its text to the same parser.

The engine is created lazily on the first image so importing this package (or
starting the app) never pulls in ``cv2`` / ``requests``.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

from .settings import AutoReplySettings  # noqa: F401 - public for callers


class OrderIdDetector:
    def __init__(
        self,
        config: Any = None,
        rules: Any = None,
        temp_dir: str = "",
        logger: Any = None,
        engine: Any = None,
    ):
        self.config = config or {}
        self.log = logger
        self.temp_dir = str(temp_dir or os.path.join("assets", ".auto_reply"))
        self._rules = rules
        self._engine = engine
        self.last_text = ""

    @property
    def rules(self) -> Any:
        if self._rules is None:
            from extractor.rules import Rules

            self._rules = Rules.from_config(self.config)
        return self._rules

    @property
    def engine(self) -> Any:
        if self._engine is None:
            from ocr.engine import build_engine

            cache_dir = str(
                (self.config.get("ocr", {}) or {}).get("cache_dir")
                or os.path.join("assets", ".ocr_cache")
            )
            self._engine = build_engine(self.config, cache_dir=cache_dir)
        return self._engine

    @staticmethod
    def has_id(fields: Any) -> bool:
        """A real id (complete or cropped) counts; name/address/failed do not."""
        if not isinstance(fields, dict):
            return False
        kind = str(fields.get("type") or "").upper()
        if kind not in ("OK", "TRUNC"):
            return False
        return bool(str(fields.get("order_id") or "").strip())

    def text_has_id(self, text: str) -> bool:
        if not str(text or "").strip():
            return False
        from extractor.parser import extract_fields

        try:
            return self.has_id(extract_fields("", str(text), self.rules))
        except Exception as exc:
            self._warn("text id check failed: %s", exc)
            return False

    def first_id(self, text: str) -> str:
        """The actual id digits from typed text (empty when there is none)."""
        if not str(text or "").strip():
            return ""
        from extractor.parser import extract_fields

        try:
            return str(
                extract_fields("", str(text), self.rules).get("order_id") or ""
            ).strip()
        except Exception as exc:
            self._warn("text id extraction failed: %s", exc)
            return ""

    def _ocr(self, data: bytes) -> tuple:
        if not data:
            return "", False
        os.makedirs(self.temp_dir, exist_ok=True)
        path = os.path.join(self.temp_dir, "%s.jpg" % uuid.uuid4().hex)
        try:
            with open(path, "wb") as fh:
                fh.write(data)
            result = self.engine.run_on_file(path)
            text = str(getattr(result, "text", "") or "")
            self.last_text = text
            return text, True
        except Exception as exc:
            self._warn("image id check failed: %s", exc)
            return "", False
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def image_id(self, data: bytes) -> tuple:
        """(order id, ocr_ok) from one image — one OCR pass, no double call."""
        text, ok = self._ocr(data)
        if not ok:
            return "", False
        from extractor.parser import extract_fields

        try:
            found = extract_fields(text, "", self.rules).get("order_id") or ""
        except Exception as exc:
            self._warn("image id extraction failed: %s", exc)
            return "", False
        return str(found).strip(), True

    def first_id_from_image(self, data: bytes) -> str:
        """The actual id digits from one image (empty when there is none)."""
        return self.image_id(data)[0]

    def image_has_id(self, data: bytes) -> bool:
        return bool(self.image_id(data)[0])

    def _warn(self, message: str, *args: Any) -> None:
        if self.log is not None:
            try:
                self.log.warning(message, *args)
            except Exception:
                pass
