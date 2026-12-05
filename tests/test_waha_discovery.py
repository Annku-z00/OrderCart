"""
tests/test_waha_discovery.py
============================

Offline tests for the safe, local-only WhatsApp API auto-detection.

Nothing here touches Docker, WAHA or the network: the two side-effecting
seams (``docker inspect`` and the loopback HTTP GET) are injected, and the
``Api.auto_detect_api`` bridge is driven with a stubbed ``detect`` + a fake
client.  The point is to prove the *logic* — container ground truth first,
then the configured URL, then a short loopback probe — and that a wrong key
or a dead port is never mistaken for a hit.
"""

from __future__ import annotations

import json

import main_web
import waha_discovery


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _inspect_json(host_port="3001", api_key="container-secret", container_port="3000"):
    """A realistic ``docker inspect`` payload for the shipped container."""
    return json.dumps([
        {
            "Config": {
                "Env": [
                    "PATH=/usr/bin",
                    f"WAHA_API_KEY={api_key}",
                    "WHATSAPP_DEFAULT_ENGINE=WEBJS",
                ]
            },
            "NetworkSettings": {
                "Ports": {
                    f"{container_port}/tcp": [
                        {"HostIp": "0.0.0.0", "HostPort": str(host_port)}
                    ]
                }
            },
        }
    ])


class FakeHttp:
    """A loopback GET stand-in: only URLs in ``ok_urls`` answer 200."""

    def __init__(self, ok_urls=(), statuses=None):
        self.ok_urls = set(ok_urls)
        self.statuses = dict(statuses or {})
        self.calls = []

    def __call__(self, url, api_key, timeout):
        self.calls.append((url, api_key))
        if url in self.statuses:
            return self.statuses[url]
        return 200 if url in self.ok_urls else None


# ----------------------------------------------------------------------
# discover_from_container — pure parsing
# ----------------------------------------------------------------------
class TestDiscoverFromContainer:
    def test_reads_env_key_and_published_port(self):
        result = waha_discovery.discover_from_container(_inspect_json())
        assert result is not None
        assert result["base_url"] == "http://localhost:3001"
        assert result["api_key"] == "container-secret"
        assert result["ports"] == [3001]

    def test_missing_json_is_none(self):
        assert waha_discovery.discover_from_container(None) is None
        assert waha_discovery.discover_from_container("") is None

    def test_no_published_port_is_none(self):
        payload = json.dumps([{"Config": {"Env": []}, "NetworkSettings": {"Ports": {}}}])
        assert waha_discovery.discover_from_container(payload) is None

    def test_prefers_container_port_3000(self):
        payload = json.dumps([
            {
                "Config": {"Env": ["WAHA_API_KEY=k"]},
                "NetworkSettings": {
                    "Ports": {
                        "9999/tcp": [{"HostPort": "4000"}],
                        "3000/tcp": [{"HostPort": "3001"}],
                    }
                },
            }
        ])
        result = waha_discovery.discover_from_container(payload)
        assert result["base_url"] == "http://localhost:3001"


# ----------------------------------------------------------------------
# detect — the trust order
# ----------------------------------------------------------------------
class TestContainerNameFallback:
    def test_finds_waha_container_under_another_name(self, monkeypatch):
        def fake_inspect(name):
            return _inspect_json() if name == "waha" else None

        monkeypatch.setattr(waha_discovery, "_docker_inspect_name", fake_inspect)
        monkeypatch.setattr(waha_discovery, "_docker_list_waha", lambda: ["waha"])

        payload = waha_discovery._default_docker_inspect("ordercart-waha")
        result = waha_discovery.discover_from_container(payload)
        assert result is not None
        assert result["base_url"] == "http://localhost:3001"
        assert result["api_key"] == "container-secret"

    def test_none_when_no_container_anywhere(self, monkeypatch):
        monkeypatch.setattr(waha_discovery, "_docker_inspect_name", lambda name: None)
        monkeypatch.setattr(waha_discovery, "_docker_list_waha", lambda: [])
        assert waha_discovery._default_docker_inspect("ordercart-waha") is None

    def test_stopped_primary_container_falls_back_to_running_waha(self, monkeypatch):
        # The installer's ``ordercart-waha`` exists but is stopped (it failed to
        # bind 3001 because the seller's hand-run container already holds it), so
        # its inspect payload has empty Ports.  It must NOT short-circuit the
        # search — the running ``waha`` container is the one we want.
        stopped = json.dumps(
            [{"Config": {"Env": ["WAHA_API_KEY=dead"]}, "NetworkSettings": {"Ports": {}}}]
        )

        def fake_inspect(name):
            if name == "ordercart-waha":
                return stopped
            if name == "waha":
                return _inspect_json()
            return None

        monkeypatch.setattr(waha_discovery, "_docker_inspect_name", fake_inspect)
        monkeypatch.setattr(waha_discovery, "_docker_list_waha", lambda: ["waha"])

        payload = waha_discovery._default_docker_inspect("ordercart-waha")
        result = waha_discovery.discover_from_container(payload)
        assert result is not None
        assert result["base_url"] == "http://localhost:3001"
        assert result["api_key"] == "container-secret"


class TestDetect:
    def test_container_is_ground_truth(self):
        http = FakeHttp(ok_urls={"http://localhost:3001/api/sessions"})
        result = waha_discovery.detect(
            current_base_url="http://localhost:9999",
            current_api_key="cfg-key",
            docker_inspect=lambda name: _inspect_json(),
            http_get=http,
        )
        assert result["found"] is True
        assert result["source"] == "container"
        assert result["base_url"] == "http://localhost:3001"
        # The container's own generated key wins over whatever was configured.
        assert result["api_key"] == "container-secret"

    def test_container_key_falls_back_to_configured_when_env_missing(self):
        payload = json.dumps([
            {
                "Config": {"Env": []},
                "NetworkSettings": {"Ports": {"3000/tcp": [{"HostPort": "3001"}]}},
            }
        ])
        http = FakeHttp(ok_urls={"http://localhost:3001/api/sessions"})
        result = waha_discovery.detect(
            current_base_url="",
            current_api_key="cfg-key",
            docker_inspect=lambda name: payload,
            http_get=http,
        )
        assert result["found"] is True
        assert result["api_key"] == "cfg-key"

    def test_falls_back_to_configured_url_when_no_container(self):
        http = FakeHttp(ok_urls={"http://localhost:3001/api/sessions"})
        result = waha_discovery.detect(
            current_base_url="http://localhost:3001",
            current_api_key="cfg-key",
            docker_inspect=lambda name: None,
            http_get=http,
        )
        assert result["found"] is True
        assert result["source"] == "config"
        assert result["base_url"] == "http://localhost:3001"

    def test_probes_loopback_ports_when_nothing_configured(self):
        http = FakeHttp(ok_urls={"http://localhost:3000/api/sessions"})
        result = waha_discovery.detect(
            current_base_url="",
            current_api_key="cfg-key",
            docker_inspect=lambda name: None,
            http_get=http,
        )
        assert result["found"] is True
        assert result["source"] == "probe"
        assert result["base_url"] == "http://localhost:3000"

    def test_wrong_key_is_never_a_hit(self):
        # The server exists but rejects the key on every candidate -> not found.
        statuses = {
            f"http://localhost:{p}/api/sessions": 401
            for p in (3001, 3000, 3002, 3003)
        }
        http = FakeHttp(statuses=statuses)
        result = waha_discovery.detect(
            current_base_url="http://localhost:3001",
            current_api_key="wrong",
            docker_inspect=lambda name: _inspect_json(),
            http_get=http,
        )
        assert result["found"] is False
        assert result["error"]

    def test_nothing_anywhere_reports_not_found(self):
        result = waha_discovery.detect(
            current_base_url="",
            current_api_key="",
            docker_inspect=lambda name: None,
            http_get=FakeHttp(),
        )
        assert result["found"] is False
        assert "No WhatsApp API" in result["error"]

    def test_docker_inspect_exception_is_swallowed(self):
        def boom(name):
            raise RuntimeError("docker exploded")

        http = FakeHttp(ok_urls={"http://localhost:3001/api/sessions"})
        result = waha_discovery.detect(
            current_base_url="http://localhost:3001",
            current_api_key="k",
            docker_inspect=boom,
            http_get=http,
        )
        assert result["found"] is True
        assert result["source"] == "config"


# ----------------------------------------------------------------------
# Api.auto_detect_api — the bridge
# ----------------------------------------------------------------------
class FakeClient:
    def __init__(self, sessions):
        self._sessions = sessions

    def list_sessions(self):
        return self._sessions

    def close(self):
        pass


def _make_api(tmp_path, monkeypatch):
    monkeypatch.setattr(main_web, "ROOT", str(tmp_path))
    return main_web.Api()


class TestApiAutoDetect:
    def test_persists_the_found_endpoint(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)

        monkeypatch.setattr(
            waha_discovery, "detect",
            lambda **kw: {
                "found": True,
                "base_url": "http://localhost:3001/",
                "api_key": "container-secret",
                "sessions": 0,
                "source": "container",
                "error": "",
            },
        )

        from whatsapp import api_client as api_mod

        monkeypatch.setattr(
            api_mod.WhatsAppAPIClient, "from_config",
            classmethod(lambda cls, cfg: FakeClient([{"name": "a"}, {"name": "b"}])),
        )

        result = api.auto_detect_api()

        assert result["ok"] is True
        assert result["base_url"] == "http://localhost:3001"  # trailing slash gone
        assert result["sessions"] == 2
        assert result["source"] == "container"
        # In-memory config updated …
        assert api.config["whatsapp_api"]["base_url"] == "http://localhost:3001"
        assert api.config["whatsapp_api"]["api_key"] == "container-secret"
        # … and written to disk next to the app.
        assert (tmp_path / "config.yaml").exists()

    def test_not_found_is_reported_not_raised(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        monkeypatch.setattr(
            waha_discovery, "detect",
            lambda **kw: {
                "found": False, "base_url": "", "api_key": "",
                "sessions": 0, "source": "",
                "error": "No WhatsApp API found on this machine. Is WAHA running?",
            },
        )
        result = api.auto_detect_api()
        assert result["ok"] is False
        assert "No WhatsApp API" in result["error"]

    def test_list_sessions_failure_surfaces_an_error(self, tmp_path, monkeypatch):
        api = _make_api(tmp_path, monkeypatch)
        monkeypatch.setattr(
            waha_discovery, "detect",
            lambda **kw: {
                "found": True, "base_url": "http://localhost:3001",
                "api_key": "k", "sessions": 0, "source": "container", "error": "",
            },
        )

        from whatsapp import api_client as api_mod

        def boom(cls, cfg):
            raise RuntimeError("401 Unauthorized")

        monkeypatch.setattr(
            api_mod.WhatsAppAPIClient, "from_config", classmethod(boom)
        )

        result = api.auto_detect_api()
        assert result["ok"] is False
        assert "could not list sessions" in result["error"]
