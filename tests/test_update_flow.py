"""Permission-gated, fully automatic update flow (offline seams only)."""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

import updater
from update_flow import UpdateFlow


def _path_payload(text):
    return "$PayloadDir" in text


def test_staging_is_outside_appdir_and_tagged(tmp_path, monkeypatch):
    """A read-only Program Files install must never hold the staged ZIP."""
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(temp))

    path = updater.update_staging_dir({"latest": "2.3.4"})
    assert str(temp) in path
    assert "OrderCart_update" in path
    assert path.endswith("2.3.4")


def test_app_dir_writable(tmp_path):
    assert updater.app_dir_writable(str(tmp_path)) is True
    assert updater.app_dir_writable(str(tmp_path / "does-not-exist")) is False


def test_elevated_launch_awaits_uac_before_starting_the_swap(monkeypatch):
    seen = []

    def elevator(powershell, arguments, app_dir):
        seen.append((powershell, arguments, app_dir))

    monkeypatch.setattr(updater, "powershell_path", lambda: sys.executable)
    result = updater.launch_apply_script(
        r"C:\tmp\OrderCart_update\9.9.9\apply_update.ps1",
        42,
        r"C:\Program Files\OrderCart",
        r"C:\tmp\OrderCart_update\9.9.9\extracted",
        elevate=True,
        elevator=elevator,
    )

    assert result is None  # no detached child: the elevated script waits on PID
    assert seen and seen[0][0] == sys.executable
    assert "apply_update.ps1" in seen[0][1]
    assert "-ProcessId 42" in seen[0][1]
    assert seen[0][2] == r"C:\Program Files\OrderCart"


def test_elevated_launch_decline_raises(monkeypatch):
    def declined(powershell, arguments, app_dir):
        raise updater.UpdateError("UAC elevation was declined (code 1223)")

    monkeypatch.setattr(updater, "powershell_path", lambda: sys.executable)
    with pytest.raises(updater.UpdateError, match="declined"):
        updater.launch_apply_script(
            r"C:\tmp\apply.ps1", 42, r"C:\Program Files\OrderCart", r"C:\tmp",
            elevate=True, elevator=declined,
        )


def test_apply_script_detects_nested_payload_and_retries_locks():
    text = updater.apply_script_text()
    assert _path_payload(text)
    assert "Get-ChildItem -LiteralPath $SourceDir -Recurse -File -Filter $ExeName" in text
    # Log at AppDir\logs\update.log with a %TEMP% fallback.
    assert "Join-Path $AppDir 'logs'" in text
    assert "Join-Path $env:TEMP 'OrderCart_update_logs'" in text
    assert "'update.log'" in text
    # Bounded 20 s / 500 ms wait for the old PID, then retried file operations.
    assert "AddSeconds(20)" in text
    assert "Milliseconds 500" in text
    assert "function Invoke-WithRetry" in text
    assert "Invoke-WithRetry { Move-Item" in text
    assert "Invoke-WithRetry { Copy-Item" in text
    # Customer data is still protected after the swap.
    for name in ("config.yaml", "orders.csv", "state", "logs", "assets"):
        assert f"'{name}'" in text


def test_permission_gate_blocks_only_when_required():
    flow = UpdateFlow(checker=lambda **kwargs: {"ok": True})
    assert flow.granted is True
    assert flow.authorize()["ok"] is True

    busy = flow.authorize(busy=True)
    assert busy["ok"] is False
    assert "Stop the current run" in busy["error"]

    flow.deny()
    denied = flow.authorize()
    assert denied["ok"] is False
    assert denied["permission_required"] is True

    flow.grant("ui-click")
    assert flow.authorize()["ok"] is True


def test_background_check_caches_and_pushes():
    results = []
    calls = []

    def checker(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "latest": "9.9.9"}

    flow = UpdateFlow(checker=checker, on_result=results.append)
    assert flow.check()["started"] is True
    thread = flow._thread
    assert thread is not None and thread is not threading.current_thread()
    thread.join(3)

    assert len(calls) == 1
    assert results == [{"ok": True, "latest": "9.9.9"}]
    cached = flow.check()
    assert cached["latest"] == "9.9.9"
    assert len(calls) == 1
    assert flow.check(manual=True)["started"] is True
    flow._thread.join(3)
    assert len(calls) == 2


def test_check_respects_disabled_and_startup_flags():
    flow = UpdateFlow(checker=lambda **kwargs: {"ok": True})
    assert flow.check(enabled=False)["disabled"] is True
    assert flow.check(check_on_start=False)["skipped"] is True
    assert flow._thread is None


def test_cancel_is_not_overwritten_by_a_late_stager_failure():
    """A cancel that lands mid-download must win over the worker's error."""
    flow = UpdateFlow(checker=lambda **kwargs: {})
    flow.grant("ui")

    def failing_stager(info, root, progress=None):
        flow.cancel()
        raise RuntimeError("download aborted late")

    started = flow.start_download(
        {"latest": "9.9.9"}, stager=failing_stager, root="."
    )
    thread = flow._download_thread
    assert thread is not None
    thread.join(3)
    assert started["started"] is True
    assert flow.state()["phase"] == "cancelled"
    assert flow.state()["error"] == ""


def test_a_cancel_landing_between_verifying_and_ready_still_wins():
    """The race: cancel() fires while the worker is about to publish "ready".

    The final phase transition re-checks the cancel INSIDE the lock that
    writes it, so a cancel that lands after the worker's last check but
    before "ready" is published cannot be overwritten: the payload is
    discarded and the phase stays "cancelled".
    """
    flow = UpdateFlow(checker=lambda **kwargs: {})
    flow.grant("ui")
    staged = {"ok": True, "sha256": "abc", "size": 10, "update_dir": ""}

    def stager(info, root, progress=None):
        # Cancel exactly when the worker flips to "verifying" - the worker's
        # own pre-ready check has already run by then.
        flow._set_phase("verifying")
        flow.cancel()
        return staged

    started = flow.start_download({"latest": "9.9.9"}, stager=stager, root=".")
    thread = flow._download_thread
    assert thread is not None
    thread.join(3)
    assert started["started"] is True
    state = flow.state()
    assert state["phase"] == "cancelled"
    assert state["staged"] is None


def test_a_normal_download_still_reaches_ready():
    """The fix must not break the happy path."""
    flow = UpdateFlow(checker=lambda **kwargs: {})
    flow.grant("ui")
    staged = {"ok": True, "sha256": "abc", "size": 10, "update_dir": ""}
    flow.start_download(
        {"latest": "9.9.9"},
        stager=lambda info, root, progress=None: staged,
        root=".",
    )
    thread = flow._download_thread
    assert thread is not None
    thread.join(3)
    state = flow.state()
    assert state["phase"] == "ready"
    assert state["staged"] == staged


def test_graceful_shutdown_releases_both_and_tolerates_errors():
    order = []

    flow = UpdateFlow(checker=lambda **kwargs: {})
    report = flow.graceful_shutdown(
        stop_auto_reply=lambda: order.append("auto-reply"),
        stop_sessions=lambda: order.append("neonize"),
    )
    assert report == {"auto_reply": True, "sessions": True}
    assert order == ["auto-reply", "neonize"]

    def broken():
        raise RuntimeError("already stopped")

    report = flow.graceful_shutdown(
        stop_auto_reply=broken, stop_sessions=lambda: order.append("again")
    )
    assert report == {"auto_reply": False, "sessions": True}
    assert order[-1] == "again"


@pytest.mark.skipif(os.name != "nt", reason="PowerShell replacement is Windows only")
def test_nested_payload_is_installed_by_the_real_script(tmp_path):
    """Both archive shapes work without any manual copying."""
    app = tmp_path / "Install"
    stage = tmp_path / "staging"
    payload = stage / "extracted" / "OrderCart"
    (app / "_internal").mkdir(parents=True)
    (payload / "_internal").mkdir(parents=True)
    (app / "OrderCart.exe").write_bytes(b"old")
    (app / "config.yaml").write_text("keep: yes", encoding="utf-8")
    (app / "orders.csv").write_text("1,2", encoding="utf-8")
    (payload / "OrderCart.exe").write_bytes(b"new")
    (payload / "VERSION").write_text("9.9.9\n", encoding="utf-8")

    script, _secret = updater.write_apply_script(str(stage))
    result = updater.subprocess.run(
        [
            updater.powershell_path(), "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", script,
            "-ProcessId", "0", "-AppDir", str(app),
            "-SourceDir", str(stage / "extracted"), "-ExeName", "OrderCart.exe",
            "-SkipWait", "-NoRelaunch",
        ],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "OrderCart.exe").read_bytes() == b"new"
    assert (app / "VERSION").read_text(encoding="utf-8").strip() == "9.9.9"
    assert (app / "config.yaml").read_text(encoding="utf-8") == "keep: yes"
    assert (app / "orders.csv").read_text(encoding="utf-8") == "1,2"
    assert (app / "logs" / "update.log").is_file()
