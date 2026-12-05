"""
tests/test_keymaker_payload.py
==============================

The seller's tool is a native Win32 binary, and the one part of it that can
silently corrupt the online licence database is the string plumbing around the
Gist:

* the ledger is escaped into the ``PATCH`` body, and
* GitHub's answer is read back with a hand-rolled unescaper.

A stray quote or a raw newline in that body would make GitHub store a broken
ledger, and every key minted afterwards would stop verifying in OrderCart.
``tools/keymaker_selftest.c`` #includes ``admin_keymaker/KeyMaker.c`` so it
calls the *real* static functions (nothing to drift out of sync) and checks the
round trip without a network or a GitHub token.  This test compiles and runs
that harness and then hands the printed body to Python's ``json`` module, so
the escaping is judged by a real parser rather than by the code under test.

Skipped when no C compiler is on ``PATH`` - the same "environment not there,
nothing to prove" rule the other optional checks follow.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "tools" / "keymaker_selftest.c"
KEYMAKER_C = ROOT / "admin_keymaker" / "KeyMaker.c"

#: Windows libs the Win32 app (and therefore the harness that includes it) needs.
LIBS = (
    "-lcomctl32",
    "-lwinhttp",
    "-lcrypt32",
    "-lbcrypt",
    "-lshlwapi",
    "-lshell32",
    "-lgdi32",
    "-luser32",
)

GCC = shutil.which("gcc")

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or not GCC,
    reason="needs Windows and a C compiler (gcc) on PATH",
)


@pytest.fixture(scope="module")
def selftest_output(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Compile the harness once and return what it printed (PASS expected)."""
    assert KEYMAKER_C.is_file() and HARNESS.is_file()
    out_dir = tmp_path_factory.mktemp("keymaker_selftest")
    exe = out_dir / "keymaker_selftest.exe"
    build = subprocess.run(
        [GCC, str(HARNESS), "-o", str(exe), "-mconsole", "-std=gnu99", "-Wall",
         "-Wextra", *LIBS],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert build.returncode == 0, f"the harness did not compile:\n{build.stderr}"
    warnings = [ln for ln in build.stderr.splitlines() if "warning" in ln]
    assert not warnings, "the harness must compile warning-free:\n" + "\n".join(warnings)

    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, f"self-test failed:\n{run.stdout}\n{run.stderr}"
    assert "SELFTEST: PASS" in run.stdout, run.stdout
    return run.stdout


def _section(text: str, name: str) -> str:
    """The text between ``<NAME>-BEGIN`` and ``<NAME>-END`` (one line each)."""
    marker = re.search(rf"^{name}-BEGIN\n(.*?)\n{name}-END$", text, re.S | re.M)
    assert marker, f"{name} section missing from the self-test output"
    return marker.group(1)


def test_keymaker_json_selftest_passes(selftest_output: str) -> None:
    """The C round trip (escape -> PATCH body -> read back) is byte-exact."""
    assert "FAIL " not in selftest_output
    assert "ok   plain ledger round-trips" in selftest_output
    assert "ok   quotes/backslashes/tab/CRLF/utf8 round-trip" in selftest_output


def test_publish_body_is_a_valid_github_gist_patch(selftest_output: str) -> None:
    """A real JSON parser must accept the body, and it must carry the ledger."""
    body = _section(selftest_output, "BODY")
    ledger = _section(selftest_output, "LEDGER")

    parsed = json.loads(body)          # a raw newline or a stray quote fails here
    assert list(parsed) == ["files"]
    assert set(parsed["files"]) == {"gistfile1.txt"}
    assert parsed["files"]["gistfile1.txt"]["content"] == ledger
    assert "\n" not in body            # the whole body is one JSON line


def test_publish_file_name_matches_the_reader(selftest_output: str) -> None:
    """Publisher and reader must name the same file in the Gist."""
    from client_guard import pubkey
    from msguard import gist

    body = json.loads(_section(selftest_output, "BODY"))
    c_file = next(iter(body["files"]))
    assert c_file == pubkey.GIST_FILE == gist.GIST_FILE == "gistfile1.txt"


def test_gist_id_matches_the_client() -> None:
    """A Gist id changed in one half only would publish where nobody looks."""
    from client_guard import pubkey
    from msguard import gist

    source = KEYMAKER_C.read_text(encoding="utf-8", errors="replace")
    defined = re.search(r'#define\s+DEFAULT_GIST_ID\s+L"([0-9a-fA-F]+)"', source)
    assert defined, "KeyMaker.c no longer defines DEFAULT_GIST_ID"
    assert defined.group(1) == pubkey.GIST_ID == gist.DEFAULT_GIST_ID


def _handler(source: str, name: str) -> str:
    """The body of ``static void <name>(...)`` in the C source.

    Matches the definition only - ``[^;]*?`` stops the signature from reaching
    past a forward declaration (``static void foo(...);``) into the next
    function, so a prototype costs nothing here.
    """
    pattern = re.compile(rf"static void {name}\([^;]*?\)\s*\n\{{")
    match = pattern.search(source)
    assert match, f"no definition of {name}() in the C source"
    start = source.index("{", match.start())
    end = source.index("\n}\n", start)
    return source[start:end]


def test_a_revoke_publishes_itself() -> None:
    """Revoke must reach the Gist in the same click.

    A revoke that only rewrote ``licenses.json`` beside the exe left the
    customer's app working (and the licence looking valid) until the seller
    happened to press *Git Push / Publish* - the whole point of a revoke is
    that it bites on the next check.
    """
    body = _handler(KEYMAKER_C.read_text(encoding="utf-8", errors="replace"), "on_revoke")
    assert "auto_publish(" in body, "Revoke no longer publishes"
    assert 'auto_publish(L"Revoked"' in body
    # The upload has to happen *after* the signer rewrote the local ledger,
    # otherwise the Gist would receive the previous document.
    assert body.index("run_signer(") < body.index("auto_publish(")


def test_a_delete_publishes_itself() -> None:
    """Delete must reach the Gist too - a deleted row must stop working."""
    body = _handler(KEYMAKER_C.read_text(encoding="utf-8", errors="replace"), "on_delete")
    assert 'auto_publish(L"Removed"' in body
    assert body.index("run_signer(") < body.index("auto_publish(")


def test_the_publisher_reads_the_signed_local_ledger() -> None:
    """The bytes uploaded are the ones the signer just wrote, never a rebuild."""
    source = KEYMAKER_C.read_text(encoding="utf-8", errors="replace")
    body = _handler(source, "auto_publish")
    assert "read_local_ledger()" in body
    assert "gist_write_text(" in body
    # No token must not be a hard failure: the change is local, the seller is
    # told to press Git Push, and the manual path keeps working.
    assert "g_token[0]" in body, "a missing token must be handled, not fatal"
    assert "Git Push" in body


def _command_case(source: str, control_id: str) -> str:
    """The text of one ``case <id>:`` block in the ``WM_COMMAND`` switch."""
    start = source.index(f"        case {control_id}:")
    rest = source[start:]
    stops = [pos for pos in (rest.find("\n        case "), rest.find("\n        }"))
             if pos != -1]
    assert stops, f"case {control_id} has no terminator"
    return rest[:min(stops)]


def _message_case(source: str, name: str) -> str:
    """The text of one ``case <name>:`` block in the main window procedure."""
    start = source.index(f"    case {name}:")
    rest = source[start:]
    end = rest.find("\n    case ")
    return rest[:end] if end != -1 else rest


def test_generate_no_longer_wipes_the_preset_tag() -> None:
    """Generate must send the preset the seller chose, not a hard-coded "none".

    ``IDC_GO`` used to clear ``GWLP_USERDATA`` right before ``on_generate()``,
    so every key went out with ``preset:"none"`` - and Lifetime ("never
    expires") became 2099-12-31 instead of ``preset:"lifetime"``.
    """
    source = KEYMAKER_C.read_text(encoding="utf-8", errors="replace")

    go = _command_case(source, "IDC_GO")
    assert "on_generate()" in go, "IDC_GO no longer calls on_generate"
    assert "SetWindowLongPtrW(g_date" not in go, \
        "IDC_GO must not wipe the preset tag before generating"

    generate = _handler(source, "on_generate")
    assert "GetWindowLongPtrW(g_date, GWLP_USERDATA)" in generate, \
        "on_generate must read the preset tag choose_preset stored"

    # choose_preset stays the only writer of the tag on the preset buttons.
    preset = _handler(source, "choose_preset")
    assert "SetWindowLongPtrW(g_date, GWLP_USERDATA" in preset


def test_the_date_picker_clears_the_preset_only_on_a_user_change() -> None:
    """A calendar click drops the preset; the picker's own date writes do not.

    ``DTM_SETSYSTEMTIME`` also sends ``DTN_DATETIMECHANGE``, so the clear has
    to live behind an ``idFrom``/``GDT_VALID`` guard and ``choose_preset`` has
    to write the tag *after* it sets the date - otherwise Lifetime would wipe
    its own tag the moment it wrote 2099-12-31.  Every other notification must
    fall through to the default handler (``break``) so the dark-mode painting
    and the rest of the window keep working.
    """
    source = KEYMAKER_C.read_text(encoding="utf-8", errors="replace")

    assert "case WM_NOTIFY:" in source, "the picker change is not observed"

    notify = _message_case(source, "WM_NOTIFY")
    assert "DTN_DATETIMECHANGE" in notify
    assert "idFrom" in notify and "IDC_DATE" in notify, \
        "only our date picker's notification may be handled"
    assert "GDT_VALID" in notify, "a cleared date is not a date change"
    assert "SetWindowLongPtrW(g_date" in notify
    assert notify.index("GDT_VALID") < notify.index("SetWindowLongPtrW(g_date"), \
        "the preset must be cleared only under the GDT_VALID guard"
    assert "break;" in notify, "other notifications must reach DefWindowProc"

    # The tag is written after the date, so the notification it fires cannot
    # clear it (Lifetime survives its own 2099-12-31 write).
    preset = _handler(source, "choose_preset")
    assert preset.index("set_lifetime()") < preset.index(
        "SetWindowLongPtrW(g_date, GWLP_USERDATA"), \
        "choose_preset must set the date first, then the tag"

