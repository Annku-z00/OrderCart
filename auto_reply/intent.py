"""Optional semantic intent layer (paraphrase-multilingual-MiniLM).

This is a *small allowlist*, not a chatbot.  When enabled, the brain recognises
five things a customer might ask and answers each with one fixed template:

    ask_order_id · sent_it · price · delivery · thanks

Anything else is left unanswered — "reply to a few things, not all".  An order
ID found by the detector still wins over every intent (see brain.py).

Runtime is deliberately pluggable (the seller picks a backend later):

* ``embedder=None``  → keyword fallback.  No download, no new dependency,
  English + Hinglish + Hindi substrings.  This is the shipped default.
* ``embedder=SentenceTransformerEmbedder("paraphrase-multilingual-MiniLM-L12-v2")``
  → cosine similarity over example utterances.  Import of
  ``sentence_transformers`` happens only inside that class, never at module
  level, so the app stays lazy.

A future ONNX / fastembed backend only has to implement ``encode(texts)``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

ASK_ORDER_ID = "ask_order_id"
SENT_IT = "sent_it"
PRICE = "price"
DELIVERY = "delivery"
THANKS = "thanks"

#: Which reply each intent maps to.  ``ask`` reuses the existing ask template;
#: the others have their own templates in AutoReplySettings.
INTENT_ACTION: Dict[str, str] = {
    ASK_ORDER_ID: "ask",
    SENT_IT: "ack",
    PRICE: "price",
    DELIVERY: "delivery",
    THANKS: "thanks",
}

#: Example utterances used by the embedding matcher (Hinglish first — that is
#: what customers actually type).  The keyword fallback uses KEYWORDS below.
EXAMPLES: Dict[str, List[str]] = {
    ASK_ORDER_ID: [
        "order id kahan hai", "order id kaise pata karein", "order number bheju?",
        "screenshot bhejun?", "where is the order id", "send order id screenshot",
        "order id kya hai", "yahan order id nahi dikha",
    ],
    SENT_IT: [
        "bhej diya", "check karo", "dekh liya?", "done", "i sent it",
        "screenshot bhej diya", "ordered check please", "ho gaya",
    ],
    PRICE: [
        "price kya hai", "kitna hoga", "rate kya hai", "how much does it cost",
        "price bataiye", "is price final", "kitne paise lagenge",
    ],
    DELIVERY: [
        "delivery kab hogi", "kab aayega", "delivery date kya hai",
        "when will it arrive", "order kab milega", "ship kab hoga",
    ],
    THANKS: [
        "thanks", "thank you", "dhanyavaad", "shukriya", "ok thanks",
        "bahut dhanyavaad",
    ],
}

#: Substrings for the no-dependency fallback.  Matched case-insensitively; the
#: count of distinct keywords hit is the score, so "order id kahan hai" beats a
#: stray "ok".
KEYWORDS: Dict[str, List[str]] = {
    ASK_ORDER_ID: [
        "order id", "order number", "screenshot", "bheju", "bhejun", "kahan",
        "kaise", "pata karein", "where is",
    ],
    SENT_IT: [
        "bhej diya", "bhejdiya", "check karo", "dekh liya", "done",
        "i sent", "ho gaya", "screenshot bhej",
    ],
    PRICE: [
        "price", "kitna", "kitne", "rate", "how much", "paise", "cost",
    ],
    DELIVERY: [
        "delivery", "kab aayega", "kab milega", "kab hogi", "when will",
        "ship", "arrive",
    ],
    THANKS: [
        "thanks", "thank you", "dhanyavaad", "shukriya",
    ],
}

_WORD = re.compile(r"[^\w\s]+", re.UNICODE)


@dataclass
class IntentResult:
    intent: str = ""
    action: str = ""
    score: float = 0.0
    matched_by: str = ""


class SentenceTransformerEmbedder:
    """The real MiniLM backend.  Imported only when constructed."""

    def __init__(self, model_name: str = "paraphrase-multilingual-MiniLM-L12-v2"):
        from sentence_transformers import SentenceTransformer  # lazy

        self.model = SentenceTransformer(model_name)

    def encode(self, texts: Sequence[str]) -> List[List[float]]:
        vectors = self.model.encode(list(texts), convert_to_numpy=True)
        return [list(map(float, vector)) for vector in vectors]


class IntentMatcher:
    def __init__(
        self,
        embedder: Any = None,
        threshold: float = 0.55,
        examples: Optional[Dict[str, List[str]]] = None,
        keywords: Optional[Dict[str, List[str]]] = None,
    ):
        self.embedder = embedder
        self.threshold = float(threshold)
        self.examples = examples or EXAMPLES
        self.keywords = keywords or KEYWORDS
        self._vectors: Dict[str, List[List[float]]] = {}
        if self.embedder is not None:
            self.fit()

    def fit(self) -> None:
        """Encode the example utterances once (expensive, done at start-up)."""
        if self.embedder is None:
            return
        flat: List[str] = []
        owners: List[str] = []
        for intent, phrases in self.examples.items():
            for phrase in phrases:
                flat.append(phrase)
                owners.append(intent)
        vectors = self.embedder.encode(flat)
        for intent, vector in zip(owners, vectors):
            self._vectors.setdefault(intent, []).append(vector)

    def match(self, text: str) -> IntentResult:
        raw = str(text or "").strip()
        if not raw:
            return IntentResult()
        if self.embedder is not None:
            return self._match_embedding(raw)
        return self._match_keywords(raw)

    # -- semantic -------------------------------------------------------
    def _match_embedding(self, text: str) -> IntentResult:
        vector = self.embedder.encode([text])[0]
        best_intent, best_score = "", 0.0
        for intent, vectors in self._vectors.items():
            for example in vectors:
                score = _cosine(vector, example)
                if score > best_score:
                    best_intent, best_score = intent, score
        if best_score < self.threshold:
            return IntentResult()
        return IntentResult(
            intent=best_intent, action=INTENT_ACTION.get(best_intent, ""),
            score=round(best_score, 4), matched_by="embedding",
        )

    # -- keyword fallback ------------------------------------------------
    def _match_keywords(self, text: str) -> IntentResult:
        lowered = " " + _WORD.sub(" ", text.lower()) + " "
        best_intent, best_score = "", 0
        for intent, words in self.keywords.items():
            score = sum(1 for word in words if word in lowered)
            if score > best_score:
                best_intent, best_score = intent, score
        if best_score == 0:
            return IntentResult()
        return IntentResult(
            intent=best_intent, action=INTENT_ACTION.get(best_intent, ""),
            score=float(best_score), matched_by="keyword",
        )


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_a = math.sqrt(sum(a * a for a in left))
    norm_b = math.sqrt(sum(b * b for b in right))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)
