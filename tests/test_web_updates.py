"""
tests/test_web_updates.py
=========================

The bridge side of the update channel: the legacy commit check
(``Api.check_updates`` / ``Api.apply_update`` / ``Api.open_repo``) and the
shipped GitHub Releases updater (``Api.check_release_updates`` /
``Api.start_release_update`` / ``Api.open_releases``).

``updater`` itself is covered offline in ``tests/test_updater.py`` and
``tests/test_release_updater.py``; here the network / download / replacement
calls are replaced so the tests only assert the wiring (cache, config,
running-run guard, push channel, staging hand-off).
"""

from __future__ import annotations

import os
import threading

import main_web


class FakeWindow:
    def __init__(self) -> None:
        self.snippets = []

    def evaluate_js(self, snippet):  # pragma: no cover - trivial
        self.snippets.append(snippet)


def make_api(tmp_path, monkeypatch):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    return main_web.Api()


class _InlineThread:
    """A Thread stand-in that runs its target immediately, in order.

    The auto-install path spawns a worker thread; running it inline keeps the
    test deterministic instead of racing a real thread.
    """

    def __init__(self, target=None, args=(), kwargs=None, **ignored):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


def fake_result(**overrides):
    result = {
        "ok": True,
        "update_available": False,
        "current": "a" * 40,
        "current_short": "aaaaaaa",
        "latest": "a" * 40,
        "latest_short": "aaaaaaa",
        "message": "Up to date",
        "branch": "main",
        "checked_at": "2026-11-03 10:00:00",
    }
    result.update(overrides)
    return result


class TestCheckUpdates:
    def test_settings_carry_the_version_and_update_preferences(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)

        cfg = api.get_settings()

        assert cfg["version"] == main_web.APP_VERSION
        assert cfg["update"]["repo"] == "Annku-z00/OrderCart"
        assert cfg["update"]["branch"] == "main"
        assert cfg["update"]["enabled"] is True

    def test_a_disabled_check_answers_quietly(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        api.config["update"] = {"enabled": False}

        result = api.check_updates()

        assert result["disabled"] is True
        assert result["version"] == main_web.APP_VERSION

    def test_the_result_is_pushed_to_the_ui(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        window = FakeWindow()
        api.bind_window(window)
        monkeypatch.setattr(
            main_web, "check_for_update", lambda **kwargs: fake_result()
        )

        api.check_updates(True)

        assert any("setUpdateInfo(" in snippet for snippet in window.snippets)
        assert any("aaaaaaa" in snippet for snippet in window.snippets)

    def test_a_second_call_reuses_the_cached_result(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            return fake_result()

        monkeypatch.setattr(main_web, "check_for_update", fake)

        api.check_updates()
        api.check_updates()

        assert len(calls) == 1

    def test_force_asks_github_again(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            return fake_result()

        monkeypatch.setattr(main_web, "check_for_update", fake)

        api.check_updates()
        api.check_updates(True)

        assert len(calls) == 2

    def test_two_simultaneous_calls_share_one_request(self, tmp_path, monkeypatch):
        """The startup check is fired twice by pywebview - ask GitHub once."""
        import threading

        api = make_api(tmp_path, monkeypatch)
        calls = []
        started = threading.Event()
        release = threading.Event()

        def fake(**kwargs):
            calls.append(kwargs)
            started.set()
            release.wait(2)
            return fake_result()

        monkeypatch.setattr(main_web, "check_for_update", fake)

        worker = threading.Thread(target=api.check_updates, daemon=True)
        worker.start()
        assert started.wait(2)
        release.set()
        api.check_updates()
        worker.join(2)

        assert len(calls) == 1

    def test_the_config_repo_and_branch_reach_the_check(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        api.config["update"] = {"repo": "someone/fork", "branch": "dev"}
        seen = {}

        def fake(**kwargs):
            seen.update(kwargs)
            return fake_result()

        monkeypatch.setattr(main_web, "check_for_update", fake)
        api.check_updates(True)

        assert seen["repo"] == "someone/fork"
        assert seen["branch"] == "dev"
        assert seen["root"] == str(tmp_path)


class TestApplyUpdate:
    def test_it_is_refused_while_a_run_is_active(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        api._running.set()

        result = api.apply_update()

        assert result["ok"] is False
        assert "Stop the current run" in result["error"]

    def test_it_pulls_the_configured_branch(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        api.config["update"] = {"branch": "main"}
        seen = {}

        def fake_apply(**kwargs):
            seen.update(kwargs)
            return {"ok": True, "restart": True}

        monkeypatch.setattr(main_web, "apply_git_update", fake_apply)

        result = api.apply_update()

        assert result["ok"] is True
        assert seen["root"] == str(tmp_path)
        assert seen["branch"] == "main"


class TestOpenRepo:
    def test_it_opens_the_configured_repository(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        api.config["update"] = {"repo": "Annku-z00/OrderCart"}
        opened = []
        monkeypatch.setattr(
            main_web.os, "startfile", lambda url: opened.append(url), raising=False
        )

        result = api.open_repo()

        assert result["ok"] is True
        assert opened == ["https://github.com/Annku-z00/OrderCart"]


class TestUpdateUi:
    """The script and the page must agree on every id the update modal touches."""

    ELEMENTS = (
        "update-overlay",
        "update-modal-close",
        "update-modal-version",
        "update-modal-size",
        "update-modal-published",
        "update-modal-notes",
        "update-progress-wrap",
        "update-progress-fill",
        "update-progress-text",
        "update-modal-msg",
        "update-modal-later",
        "update-modal-now",
        "btn-check-updates",
        "btn-apply-update",
        "btn-open-github",
        "update-current",
        "update-latest",
        "update-status",
        "updates-msg",
        "app-version",
    )

    def test_every_update_element_exists_in_both_files(self):
        import os

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "ui", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with open(os.path.join(root, "ui", "app.js"), encoding="utf-8") as fh:
            script = fh.read()

        for element in self.ELEMENTS:
            assert f'id="{element}"' in html, element
            assert f'"{element}"' in script, element

    def test_the_python_side_pushes_the_update_payload(self, tmp_path, monkeypatch):
        api = make_api(tmp_path, monkeypatch)
        window = FakeWindow()
        api.bind_window(window)

        api._push_update({"ok": True, "latest_short": "abc1234"})

        assert len(window.snippets) == 1
        assert window.snippets[0].startswith("setUpdateInfo(")
        assert "abc1234" in window.snippets[0]


# ---------------------------------------------------------------------------
# GitHub Releases channel
# ---------------------------------------------------------------------------
def release_result(**overrides):
    result = {
        "ok": True,
        "release": True,
        "version": main_web.APP_VERSION,
        "latest": "9.9.9",
        "tag": "v9.9.9",
        "update_available": True,
        "can_update": True,
        "notes": "Faster OCR",
        "size": 4096,
        "published": "2026-11-16T10:00:00Z",
        "asset_name": "OrderCart_Portable_v9.9.9.zip",
        "asset_url": "https://github.com/Annku-z00/OrderCart-Updates/releases/download/v9.9.9/OrderCart_Portable_v9.9.9.zip",
        "sha_url": "https://github.com/Annku-z00/OrderCart-Updates/releases/download/v9.9.9/SHA256SUMS.txt",
        "repo": main_web.UPDATE_REPO,
        "url": "https://github.com/Annku-z00/OrderCart-Updates/releases",
        "checked_at": "2026-11-16 10:00:00",
    }
    result.update(overrides)
    return result


def make_release_api(tmp_path, monkeypatch):
    api = make_api(tmp_path, monkeypatch)
    api.config["update"] = {"enabled": True, "check_on_start": True}
    return api


class TestReleaseCheck:
    def test_a_disabled_channel_answers_without_a_request(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        api.config["update"] = {"enabled": False}

        result = api.check_release_updates(True)

        assert result["disabled"] is True
        assert result["version"] == main_web.APP_VERSION
        assert api._release_check_thread is None

    def test_automatic_start_checks_can_be_switched_off(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        api.config["update"] = {"enabled": True, "check_on_start": False}

        result = api.check_release_updates(False)

        assert result["skipped"] is True
        assert api._release_check_thread is None

    def test_the_check_starts_in_the_background(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        seen = {}
        release = threading.Event()

        def fake(**kwargs):
            seen.update(kwargs)
            release.wait(2)
            return release_result()

        monkeypatch.setattr(main_web, "check_release_update", fake)

        result = api.check_release_updates(True)
        assert result["started"] is True
        assert api._release_check_thread is not None
        assert api._release_check_thread is not threading.current_thread()

        release.set()
        api._release_check_thread.join(2)

        assert seen["repo"] == main_web.UPDATE_REPO
        assert seen["current"] == main_web.APP_VERSION
        assert seen["root"] == str(tmp_path)
        assert api._release_cache is not None
        assert api._release_cache["latest"] == "9.9.9"

    def test_the_answer_is_pushed_to_the_ui(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        window = FakeWindow()
        api.bind_window(window)
        monkeypatch.setattr(
            main_web,
            "check_release_update",
            lambda **kwargs: release_result(),
        )

        api.check_release_updates(True)
        assert api._release_check_thread is not None
        api._release_check_thread.join(2)

        snippets = "\n".join(window.snippets)
        assert "setUpdateInfo(" in snippets
        assert '"latest": "9.9.9"' in snippets
        assert api._pending_release is not None
        assert api._pending_release["latest"] == "9.9.9"

    def test_a_failed_check_is_pushed_without_raising(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        window = FakeWindow()
        api.bind_window(window)

        def fake(**kwargs):
            return release_result(
                ok=False,
                update_available=False,
                latest="",
                error="GitHub is down",
            )

        monkeypatch.setattr(main_web, "check_release_update", fake)

        api.check_release_updates(True)
        assert api._release_check_thread is not None
        api._release_check_thread.join(2)

        assert '"ok": false' in "\n".join(window.snippets)
        assert api._pending_release is None

    def test_a_second_call_reuses_the_cached_answer(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            return release_result()

        monkeypatch.setattr(main_web, "check_release_update", fake)

        api.check_release_updates(True)
        assert api._release_check_thread is not None
        api._release_check_thread.join(2)

        cached = api.check_release_updates(False)

        assert len(calls) == 1
        assert cached["latest"] == "9.9.9"
        assert cached.get("started") is not True

    def test_manual_check_asks_again(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            return release_result(update_available=False)

        monkeypatch.setattr(main_web, "check_release_update", fake)

        api.check_release_updates(True)
        assert api._release_check_thread is not None
        api._release_check_thread.join(2)
        api.check_release_updates(True)
        assert api._release_check_thread is not None
        api._release_check_thread.join(2)

        assert len(calls) == 2

    def test_two_simultaneous_calls_share_one_request(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        calls = []
        release = threading.Event()

        def fake(**kwargs):
            calls.append(kwargs)
            release.wait(2)
            return release_result()

        monkeypatch.setattr(main_web, "check_release_update", fake)

        api.check_release_updates(True)
        second = api.check_release_updates(True)

        assert second["checking"] is True
        assert second.get("started") is False
        assert len(calls) == 1

        release.set()
        assert api._release_check_thread is not None
        api._release_check_thread.join(2)


class TestStartReleaseUpdate:
    def test_it_is_refused_while_a_run_is_active(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        api._pending_release = release_result()
        api._running.set()

        result = api.start_release_update()

        assert result["ok"] is False
        assert "Stop the current run" in result["error"]

    def test_it_needs_a_checked_update(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)

        result = api.start_release_update()

        assert result["ok"] is False
        assert "No update has been checked" in result["error"]

    def test_it_refuses_a_non_installable_release(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        api._pending_release = release_result(
            can_update=False, note="This is a source checkout."
        )

        result = api.start_release_update()

        assert result["ok"] is False
        assert "source checkout" in result["error"]

    def test_a_verified_stage_is_launched_and_the_app_exits(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        api._pending_release = release_result()
        window = FakeWindow()
        api.bind_window(window)
        seen = {}
        terminated = threading.Event()

        def fake_stage(info, root, progress=None):
            seen["stage"] = (info, root)
            if progress:
                progress(50, 100)
            return {
                "ok": True,
                "version": "9.9.9",
                "update_dir": str(tmp_path / "_update_tmp"),
                "script": str(tmp_path / "_update_tmp" / "apply_update.ps1"),
                "payload": str(tmp_path / "_update_tmp" / "extracted" / "OrderCart_Portable"),
                "sha256": "a" * 64,
                "shared_secret": "test-secret",
            }

        def fake_launch(script, pid, app_dir, source, exe_name):
            seen["launch"] = (script, pid, app_dir, source, exe_name)

        # The app waits for the apply script's "payload ok" handshake before
        # it exits; the fake script signals it by writing the marker line.
        update_dir = tmp_path / "_update_tmp"
        update_dir.mkdir()
        (update_dir / "apply_update.log").write_text(
            "payload ok - swapping binaries", encoding="utf-8"
        )

        # Task 3.4: the handshake is MACed with the per-staging secret the
        # stage carries; the fake log line must be signed the same way.
        import base64 as _b64
        import hashlib as _hl
        import hmac as _hm

        secret = "test-secret"
        message = "payload ok - swapping binaries"
        mac = _b64.b64encode(
            _hm.new(secret.encode(), message.encode(), _hl.sha256).digest()
        ).decode()
        (update_dir / "apply_update.log").write_text(
            f"{mac} {message}", encoding="utf-8"
        )

        monkeypatch.setattr(main_web, "stage_update", fake_stage)
        monkeypatch.setattr(main_web, "launch_apply_script", fake_launch)
        monkeypatch.setattr(
            main_web, "terminate_process", lambda: terminated.set()
        )

        api.start_release_download()
        api._release_flow()._download_thread.join(3)
        result = api.start_release_update()
        assert result["ok"] is True
        assert result["version"] == "9.9.9"
        assert api._release_update_thread is not None
        api._release_update_thread.join(3)

        assert terminated.is_set()
        assert seen["stage"][1] == str(tmp_path)
        assert seen["stage"][0]["latest"] == "9.9.9"
        assert seen["launch"][1] == os.getpid()
        assert seen["launch"][2] == str(tmp_path)
        assert seen["launch"][4] == "OrderCart.exe"
        snippets = "\n".join(window.snippets)
        assert '"phase": "downloading"' in snippets
        assert "updateDownloadProgress(50, 100)" in snippets
        assert "updateApplying()" in snippets

    def test_a_failed_stage_never_launches_and_reports(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        api._pending_release = release_result()
        window = FakeWindow()
        api.bind_window(window)
        launched = []
        terminated = threading.Event()

        monkeypatch.setattr(
            main_web,
            "stage_update",
            lambda info, root, progress=None: {
                "ok": False,
                "error": "SHA-256 mismatch for OrderCart_Portable_v1.2.0.zip",
            },
        )
        monkeypatch.setattr(
            main_web, "launch_apply_script", lambda *args, **kwargs: launched.append(args)
        )
        monkeypatch.setattr(
            main_web, "terminate_process", lambda: terminated.set()
        )

        api.start_release_download()
        api._release_flow()._download_thread.join(3)

        assert launched == []
        assert terminated.is_set() is False
        assert "failed" == api._release_flow().state()["phase"]
        snippets = "\n".join(window.snippets)
        assert '"phase": "failed"' in snippets
        assert "SHA-256 mismatch" in snippets

    def test_a_launch_failure_reports_and_cleans_up(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        api._pending_release = release_result()
        window = FakeWindow()
        api.bind_window(window)
        update_dir = tmp_path / "_update_tmp"
        update_dir.mkdir()
        (update_dir / "payload.txt").write_text("x", encoding="utf-8")
        terminated = threading.Event()

        monkeypatch.setattr(
            main_web,
            "stage_update",
            lambda info, root, progress=None: {
                "ok": True,
                "update_dir": str(update_dir),
                "script": str(update_dir / "apply_update.ps1"),
                "payload": str(update_dir / "extracted" / "OrderCart_Portable"),
                "sha256": "a" * 64,
            },
        )

        def fail(*args, **kwargs):
            raise OSError("cannot spawn")

        monkeypatch.setattr(main_web, "launch_apply_script", fail)
        monkeypatch.setattr(
            main_web, "terminate_process", lambda: terminated.set()
        )

        api.start_release_download()
        api._release_flow()._download_thread.join(3)
        api.start_release_update()
        assert api._release_update_thread is not None
        api._release_update_thread.join(3)

        assert not update_dir.exists()
        assert terminated.is_set() is False
        assert "cannot spawn" in "\n".join(window.snippets)


class TestExplicitDownload:
    """A check is metadata-only; the seller starts (and can cancel) the download."""

    @staticmethod
    def _stage(tmp_path, calls=None, progress_value=None, sha="a"):
        def fake_stage(info, root, progress=None, **kwargs):
            callback = progress or kwargs.get("progress_callback")
            if calls is not None:
                calls.append((info, root))
            if callback and progress_value is not None:
                callback(*progress_value)
            return {
                "ok": True,
                "update_dir": str(tmp_path / "_update_tmp"),
                "script": str(tmp_path / "_update_tmp" / "apply_update.ps1"),
                "payload": str(tmp_path / "_update_tmp" / "extracted"),
                "sha256": sha * 64,
                # Task 3.4: the apply-script handshake is MACed with this
                # per-staging secret; the fake log line must carry it too.
                "shared_secret": "test-secret",
            }
        return fake_stage

    def _install_sandbox(self, tmp_path):
        """Everything an install needs so tests never touch the real app.

        A passing fake stage plus a successful apply-script handshake; without
        both, ``_release_update_worker`` would launch a real script and call
        ``terminate_process()`` (the app exits).  The handshake log line must
        be MAC-signed with the same secret the fake stage carries, or the app
        refuses to exit and the test hangs on the handshake.
        """
        update_dir = tmp_path / "_update_tmp"
        update_dir.mkdir(exist_ok=True)
        import base64 as _b64
        import hashlib as _hl
        import hmac as _hm

        secret = "test-secret"
        message = "payload ok - swapping binaries"
        mac = _b64.b64encode(
            _hm.new(secret.encode(), message.encode(), _hl.sha256).digest()
        ).decode()
        (update_dir / "apply_update.log").write_text(
            f"{mac} {message}", encoding="utf-8"
        )
        return update_dir

    def _no_auto_install(self, monkeypatch):
        """These tests exercise the explicit download path, not the automatic
        one.  The config flag is the source of truth: it is checked BEFORE any
        thread is started, so the auto path never runs at all (a fake Thread
        would still fire the install inline)."""
        monkeypatch.setattr(
            main_web, "launch_apply_script", lambda *args, **kwargs: None
        )
        monkeypatch.setattr(main_web, "terminate_process", lambda: None)

    def test_a_check_never_downloads_without_an_explicit_trigger(
        self, tmp_path, monkeypatch
    ):
        api = make_release_api(tmp_path, monkeypatch)
        api.config["update"]["auto_install"] = False
        api._auto_install_version = ""   # never auto-install in this test
        calls = []
        self._no_auto_install(monkeypatch)
        monkeypatch.setattr(main_web, "stage_update", self._stage(tmp_path, calls))
        monkeypatch.setattr(
            main_web, "check_release_update", lambda **kwargs: release_result()
        )

        api.check_release_updates(True)
        api._release_check_thread.join(3)

        assert calls == []          # a check alone never touches stage_update
        assert api._release_flow()._download_thread is None
        assert api._release_flow().state()["phase"] == "idle"

    def test_explicit_download_reports_progress_and_ready(
        self, tmp_path, monkeypatch
    ):
        api = make_release_api(tmp_path, monkeypatch)
        api.config["update"]["auto_install"] = False
        api._auto_install_version = ""
        window = FakeWindow()
        api.bind_window(window)
        calls = []
        self._no_auto_install(monkeypatch)
        self._install_sandbox(tmp_path)
        monkeypatch.setattr(main_web, "stage_update", self._stage(tmp_path, calls, progress_value=(25, 100)))
        monkeypatch.setattr(
            main_web, "check_release_update", lambda **kwargs: release_result()
        )

        api.check_release_updates(True)
        api._release_check_thread.join(3)
        result = api.start_release_download()
        assert result["started"] is True
        api._release_flow()._download_thread.join(3)

        assert len(calls) == 1      # exactly the one explicit download
        phase = api._release_flow().state()["phase"]
        assert phase == "ready"
        snippets = "\n".join(window.snippets)
        assert '"phase": "downloading"' in snippets
        assert "updateDownloadProgress(25, 100)" in snippets
        assert '"phase": "ready"' in snippets

    def test_cancel_discards_the_download(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        api.config["update"]["auto_install"] = False
        api._auto_install_version = ""
        release_stage = threading.Event()
        staged_dir = tmp_path / "_update_tmp"
        staged_dir.mkdir()
        self._no_auto_install(monkeypatch)

        def slow_stage(info, root, progress=None):
            release_stage.wait(3)
            return {"ok": True, "update_dir": str(staged_dir)}

        monkeypatch.setattr(main_web, "stage_update", slow_stage)
        monkeypatch.setattr(
            main_web, "check_release_update", lambda **kwargs: release_result()
        )
        api.check_release_updates(True)
        api._release_check_thread.join(3)

        assert api.start_release_download()["started"] is True
        cancelled = api.cancel_release_download()
        release_stage.set()
        api._release_flow()._download_thread.join(3)

        assert cancelled["ok"] is True
        assert api._release_flow().state()["phase"] == "cancelled"
        assert not staged_dir.exists()

    def test_one_click_install_reuses_the_explicit_download(
        self, tmp_path, monkeypatch
    ):
        api = make_release_api(tmp_path, monkeypatch)
        api.config["update"]["auto_install"] = False
        api._auto_install_version = ""
        calls = []
        self._no_auto_install(monkeypatch)
        monkeypatch.setattr(
            main_web, "stage_update", self._stage(tmp_path, calls, sha="b")
        )
        monkeypatch.setattr(
            main_web, "check_release_update", lambda **kwargs: release_result()
        )
        launched = []
        terminated = threading.Event()
        monkeypatch.setattr(
            main_web, "launch_apply_script", lambda *args, **kwargs: launched.append(args)
        )
        # The apply-script handshake must succeed before the app exits.
        self._install_sandbox(tmp_path)
        monkeypatch.setattr(main_web, "terminate_process", lambda: terminated.set())

        api.check_release_updates(True)
        api._release_check_thread.join(3)
        api.start_release_download()
        api._release_flow()._download_thread.join(3)

        result = api.start_release_update()
        assert result["ready"] is True
        api._release_update_thread.join(3)
        assert len(calls) == 1           # no second download on the click
        assert launched and terminated.is_set()


class TestUpToDateState:
    def test_backend_refuses_a_stale_available_flag_when_versions_match(
        self, tmp_path, monkeypatch
    ):
        api = make_release_api(tmp_path, monkeypatch)
        # A cached check from before the upgrade still says "available",
        # but the newest tag equals the installed version.
        api._pending_release = release_result(
            version=main_web.APP_VERSION,
            latest=main_web.APP_VERSION,
            update_available=True,
        )
        result = api.start_release_update()
        assert result["ok"] is False
        assert "up to date" in result["error"].lower()
        assert api._release_update_thread is None

    def test_ui_hides_install_until_a_verified_download_is_ready(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo, "ui", "app.js"), encoding="utf-8") as fh:
            script = fh.read()
        with open(os.path.join(repo, "ui", "index.html"), encoding="utf-8") as fh:
            html = fh.read()

        assert "function releaseIsNewer(info)" in script
        assert "if (!releaseIsNewer(info)) {" in script
        assert "isNewerVersion(info.latest, installed)" in script
        assert '"btn-apply-update").hidden = !ready' in script
        assert 'installNote.hidden = !ready' in script
        # The Download button is offered only for a newer, installable release
        # that is not already staged and not mid-download.  A bare "!newer"
        # gate would offer a download for a release that cannot be installed
        # (a source checkout) or one already verified and ready.
        assert "const showDownload = newer && canUpdate && !ready && !busyDownload;" in script
        assert "downloadBtn.hidden = !showDownload" in script
        assert "cancelBtn.hidden = !busyDownload" in script
        assert 'id="btn-download-update"' in html
        assert 'id="btn-cancel-update"' in html
        assert 'id="update-install-note"' in html
        assert "Restart &amp; Install</strong> replaces" in html
        # The install caption must start hidden, not only after the first render.
        note = html.split('id="update-install-note"', 1)[1].split(">", 1)[0]
        assert "hidden" in note


class TestUacDecline:
    def test_declining_elevation_changes_nothing_and_keeps_sessions(
        self, tmp_path, monkeypatch
    ):
        """The launcher is awaited before locks are released or the app exits."""
        import whatsapp.neonize_client as neon

        api = make_release_api(tmp_path, monkeypatch)
        window = FakeWindow()
        api.bind_window(window)
        api._pending_release = release_result()
        monkeypatch.setattr(main_web, "app_dir_writable", lambda root: False)
        monkeypatch.setattr(
            main_web, "stage_update",
            lambda info, root, progress=None: {
                "ok": True,
                "update_dir": str(tmp_path / "_update_tmp"),
                "script": str(tmp_path / "_update_tmp" / "apply_update.ps1"),
                "payload": str(tmp_path / "_update_tmp" / "extracted"),
                "sha256": "a" * 64,
                "shared_secret": "test-secret",
            },
        )

        def decline(*args, **kwargs):
            raise RuntimeError("UAC elevation was declined (code 1223)")

        monkeypatch.setattr(main_web, "launch_apply_script", decline)
        stopped = []
        monkeypatch.setattr(api, "stop_auto_reply", lambda: stopped.append("auto"))
        monkeypatch.setattr(neon, "close_all", lambda: stopped.append("neonize"))
        terminated = []
        monkeypatch.setattr(
            main_web, "terminate_process", lambda: terminated.append(True)
        )

        # The MACed handshake the app waits for before it exits.
        update_dir = tmp_path / "_update_tmp"
        update_dir.mkdir(exist_ok=True)
        import base64 as _b64
        import hashlib as _hl
        import hmac as _hm

        message = "payload ok - swapping binaries"
        mac = _b64.b64encode(
            _hm.new(b"test-secret", message.encode(), _hl.sha256).digest()
        ).decode()
        (update_dir / "apply_update.log").write_text(
            f"{mac} {message}", encoding="utf-8"
        )

        api.start_release_download()
        api._release_flow()._download_thread.join(3)
        result = api.start_release_update()
        api._release_update_thread.join(3)

        assert result["ok"] is True
        assert stopped == []          # auto-reply + neonize still running
        assert terminated == []       # the app is still up
        assert "declined" in "\n".join(window.snippets)


class TestOpenReleases:
    def test_it_opens_the_public_releases_page(self, tmp_path, monkeypatch):
        api = make_release_api(tmp_path, monkeypatch)
        opened = []
        monkeypatch.setattr(
            main_web.os, "startfile", lambda url: opened.append(url), raising=False
        )

        result = api.open_releases()

        assert result["ok"] is True
        assert opened == ["https://github.com/Annku-z00/OrderCart-Updates/releases"]



class TestAutoInstall:
    """Auto-install is an OPT-IN: a check only announces, never installs.

    The seller clicks Download / Install (or sets ``update.auto_install``);
    until then no download, restart or swap ever happens on its own.
    """

    def _api(self, tmp_path, monkeypatch, **cfg):
        api = make_release_api(tmp_path, monkeypatch)
        api.config["update"] = {"enabled": True, "check_on_start": True, **cfg}
        return api

    def test_auto_install_is_off_by_default(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch)
        assert api._update_config()["auto_install"] is False

    def test_a_newer_release_starts_the_download_without_a_click(
        self, tmp_path, monkeypatch
    ):
        api = self._api(tmp_path, monkeypatch, auto_install=True)
        started = []
        monkeypatch.setattr(
            api, "_auto_install_worker", lambda info: started.append(info["latest"])
        )
        monkeypatch.setattr(
            main_web.threading, "Thread",
            lambda target=None, args=(), **kw: _InlineThread(target, args),
        )

        api._maybe_auto_install(release_result())

        assert started == ["9.9.9"]

    def test_it_never_starts_twice_for_the_same_version(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch, auto_install=True)
        started = []
        monkeypatch.setattr(
            api, "_auto_install_worker", lambda info: started.append(info["latest"])
        )
        monkeypatch.setattr(
            main_web.threading, "Thread",
            lambda target=None, args=(), **kw: _InlineThread(target, args),
        )

        api._maybe_auto_install(release_result())
        api._maybe_auto_install(release_result())

        assert started == ["9.9.9"]

    def test_a_running_batch_defers_the_install(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch, auto_install=True)
        started = []
        monkeypatch.setattr(
            api, "_auto_install_worker", lambda info: started.append(info["latest"])
        )
        api._running.set()

        api._maybe_auto_install(release_result())

        assert started == []          # an OCR batch is never interrupted
        assert api._auto_install_version == ""

    def test_a_release_that_cannot_be_installed_is_skipped(
        self, tmp_path, monkeypatch
    ):
        api = self._api(tmp_path, monkeypatch, auto_install=True)
        started = []
        monkeypatch.setattr(
            api, "_auto_install_worker", lambda info: started.append(info["latest"])
        )

        api._maybe_auto_install(release_result(can_update=False))

        assert started == []

    def test_auto_install_can_be_switched_off(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch, auto_install=False)
        started = []
        monkeypatch.setattr(
            api, "_auto_install_worker", lambda info: started.append(info["latest"])
        )

        api._maybe_auto_install(release_result())

        assert started == []

    def test_a_failed_download_clears_the_guard_so_it_retries(
        self, tmp_path, monkeypatch
    ):
        api = self._api(tmp_path, monkeypatch, auto_install=True)
        api._auto_install_version = "9.9.9"
        monkeypatch.setattr(
            main_web, "stage_update",
            lambda info, root, progress=None: {"ok": False, "error": "boom"},
        )

        api._auto_install_worker(release_result())

        assert api._auto_install_version == ""

    def test_the_check_interval_is_clamped(self, tmp_path, monkeypatch):
        api = self._api(tmp_path, monkeypatch, auto_check_hours=0.0001)
        assert api._update_config()["auto_check_hours"] == 0.25
        api.config["update"]["auto_check_hours"] = 999
        assert api._update_config()["auto_check_hours"] == 24.0
        api.config["update"]["auto_check_hours"] = "nonsense"
        assert api._update_config()["auto_check_hours"] == 6.0
