"""
tests/test_skip_and_lookup.py
=============================

Regression tests for the two audited skip/lookup failures:

* a normal (``reprocess=False``) run must not blindly skip a chat just because
  an older build left a state row for it (``NO_IMAGE`` / ``MISSING`` /
  ``FAILED`` / an empty result).  Such a row is stale: the chat never had a
  completed extraction, so it is cleared and scanned.  A genuinely completed
  row still skips, but the terminal now prints *why* and when.
* a `MISSING` chat is diagnosed with live lookup evidence instead of one bare
  hint, and names are matched after whitespace/case normalisation.

Everything is offline: the orchestrator uses the fake API/OCR from
``test_phase3`` and the neonize store is written into ``tmp_path``.
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.orchestrator import ProcessResult, STATUS_NO_IMAGE  # noqa: E402
from state.state import StateStore  # noqa: E402
from tests.test_phase3 import (  # noqa: E402
    CONFIG,
    FakeAPI,
    FakeOCR,
    RecordingWriter,
    build_orchestrator,
    make_message,
)
from whatsapp.neonize_store import NeonizeStore  # noqa: E402

ID = 14000
CHAT = {"id": "c1", "name": str(ID)}
MESSAGES = {"c1": [make_message("m1", text="Order ID 1111222233334444")]}


def _orch(tmp_path, state, api=None, logs=None):
    api = api or FakeAPI(chats={str(ID): CHAT}, messages=MESSAGES)
    orch = build_orchestrator(
        tmp_path, api, FakeOCR(), RecordingWriter(), state=state, config=CONFIG
    )
    if logs is not None:
        orch.log_callback = logs.append
    return orch


class TestStateCompletion:
    def test_a_premature_state_row_is_not_completed(self):
        state = StateStore(":memory:")
        state.mark_processed(ID, {"type": "NO_IMAGE"})
        assert state.is_processed(ID) is True
        assert state.is_completed(ID) is False
        reason = state.skip_reason(ID)
        assert "NO_IMAGE" in reason
        assert "Reprocess" in reason
        state.close()

    def test_a_completed_state_row_is_completed_with_a_reason(self):
        state = StateStore(":memory:", scope="jeet45")
        state.mark_processed(ID, {"type": "OK", "order_id": "123"}, "2026-11-30 09:00:00")
        assert state.is_completed(ID) is True
        reason = state.skip_reason(ID)
        assert "jeet45" in reason
        assert "2026-11-30 09:00:00" in reason
        assert "123" in reason
        state.close()

    def test_an_empty_legacy_row_is_not_completed(self):
        state = StateStore(":memory:")
        state.mark_processed(ID)
        assert state.is_processed(ID) is True
        assert state.is_completed(ID) is False
        state.close()


class TestNormalRunSkipping:
    def test_stale_no_image_state_row_is_rescanned_without_reprocess(self, tmp_path):
        state = StateStore(str(tmp_path / "state.db"))
        state.mark_processed(ID, {"type": "NO_IMAGE"})
        logs = []
        summary = _orch(tmp_path, state, logs=logs).run(ID, ID)

        assert summary.skipped == 0, [r.summary_line() for r in summary.results]
        assert summary.ok == 1
        assert state.get_result(ID)["type"] == "OK"
        assert any("stale state row" in line for line in logs)

    def test_a_completed_row_still_skips_with_an_explicit_reason(self, tmp_path):
        state = StateStore(str(tmp_path / "state.db"), scope="jeet45")
        state.mark_processed(ID, {"type": "OK", "order_id": "123"})
        summary = _orch(tmp_path, state).run(ID, ID)

        assert summary.skipped == 1
        result = summary.results[0]
        assert "already processed" in result.message
        assert "jeet45" in result.message
        assert "OK" in result.message
        assert "already processed" in result.summary_line()

    def test_reprocess_rescans_a_completed_row(self, tmp_path):
        state = StateStore(str(tmp_path / "state.db"))
        state.mark_processed(ID, {"type": "OK", "order_id": "123"})
        summary = _orch(tmp_path, state).run(ID, ID, reprocess=True)

        assert summary.ok == 1
        assert summary.skipped == 0


class TestMissingDiagnosis:
    def test_lookup_evidence_is_printed_once(self, tmp_path):
        class DiagnosticAPI(FakeAPI):
            session_name = "jeet45"

            def describe_lookup(self, name):
                return {
                    "chats": 5263,
                    "contacts": 15805,
                    "exact_chats": 0,
                    "exact_contacts": 0,
                    "near_chats": ["4220 meesho"],
                }

        logs = []
        state = StateStore(str(tmp_path / "state.db"))
        orch = _orch(tmp_path, state, api=DiagnosticAPI(), logs=logs)
        orch.run(14000, 14000)

        hints = [line for line in logs if line.startswith("MISSING:")]
        assert len(hints) == 1
        assert "5263 chats" in hints[0]
        assert "15805 contacts" in hints[0]
        assert "near: 4220 meesho" in hints[0]
        assert "jeet45" in hints[0]


class TestNeonizeLookupNormalisation:
    def _store(self, tmp_path):
        store = NeonizeStore(str(tmp_path / "state"))
        store.upsert_contact(
            "gg", "918740000001@s.whatsapp.net",
            name="  4220   (Meesho)  ",
        )
        store.upsert_chat(
            "gg", "918740000001@s.whatsapp.net",
            name="  Meesho Customer  ",
            display_name="\tPriya   SHARMA\n",
        )
        store.upsert_message(
            "gg", "918740000001@s.whatsapp.net", "m1", text="hello"
        )
        return store

    def test_irregular_spaces_and_case_still_resolve(self, tmp_path):
        store = self._store(tmp_path)
        store.prepare_chat_lookup("gg")

        assert store.find_chat("gg", "  4220  ") is not None
        assert store.find_chat("gg", "priya   sharma") is not None
        store.close()

    def test_diagnosis_reports_near_names(self, tmp_path):
        store = self._store(tmp_path)
        store.prepare_chat_lookup("gg")

        info = store.describe_lookup("gg", "4220")
        assert info["chats"] == 1
        assert info["contacts"] == 1
        assert info["exact_chats"] == 0
        assert info["exact_contacts"] == 0
        assert any("4220" in name for name in info["near_chats"] + info["near_contacts"])
        store.close()


class TestZeroMessageLine:
    def test_summary_line_says_which_chat_has_no_history(self):
        result = ProcessResult(
            14000, STATUS_NO_IMAGE, chat_id="c1", messages=0
        )
        line = result.summary_line()
        assert "0 messages" in line
        assert "c1" in line
        assert "no synced history" in line
