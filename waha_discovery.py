"""
waha_discovery.py
=================

Safe, **local-only** auto-detection of the WhatsApp API (WAHA) endpoint.

A normal seller should never have to hunt for the API URL or the API key.
This module finds them for the seller by looking in two trusted, local
places only — it never scans the network, never touches a remote host and
never trusts a server it did not either start itself or that is already
configured:

1. **The container we ship.**  ``installer/waha-setup.ps1`` starts a Docker
   container called ``ordercart-waha`` and injects the generated API key as
   the ``WAHA_API_KEY`` environment variable.  ``docker inspect`` therefore
   gives us *ground truth*: the exact host port it published and the exact
   key it was given.  No guessing.
2. **Loopback probe.**  As a fallback (Docker CLI missing, or a hand-run
   container under another name) we probe a short list of ``localhost``
   ports — the one already in ``config.yaml`` first, then the common WAHA
   ports — against ``GET /api/sessions`` using the configured key.  Only a
   ``200`` answer counts; a wrong key (401) or a dead port never does.

Both paths are read-only with respect to the server.  The caller decides
what to do with the answer (``Api.auto_detect_api`` fills the Settings
fields and persists them).

Everything here is dependency-light (``json`` + ``urllib`` + ``subprocess``
from the standard library) and injectable, so the whole thing is unit-tested
without Docker, WAHA or a network.
"""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

#: The container name the installer provisions (see ``installer/waha-setup.ps1``).
DEFAULT_CONTAINER = "ordercart-waha"

#: Host ports tried when the container lookup does not decide the port.  The
#: installer publishes ``3001:3000``; ``3000`` covers a manual ``-p 3000:3000``.
DEFAULT_PORTS: tuple = (3001, 3000, 3002, 3003)

#: Per-request timeout for the loopback probe (seconds).
PROBE_TIMEOUT = 2.0

#: Subprocess timeout for ``docker inspect`` (seconds).
DOCKER_TIMEOUT = 6.0

#: The loopback prefix every probe URL is built from.  It is a module-level
#: constant (not a literal inside an f-string) on purpose: the protected build
#: encrypts top-level string constants, but a literal that only exists inside
#: an f-string cannot be encrypted without rewriting the f-string, so it used
#: to ship in plaintext in the installer.
LOCAL_BASE_URL = "http://localhost:"


# ----------------------------------------------------------------------
# Small helpers (all injectable so tests never touch the real world)
# ----------------------------------------------------------------------
def _docker_run(args: List[str]) -> Optional[str]:
    """Run a ``docker`` sub-command quietly; return stdout or ``None``.

    Never raises: a missing Docker CLI or a stopped engine returns ``None``.
    """
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=DOCKER_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout or None


def _docker_inspect_name(container: str) -> Optional[str]:
    """``docker inspect <container>`` JSON, or ``None`` when it does not exist."""
    if not container:
        return None
    return _docker_run(["docker", "inspect", container])


def _docker_list_waha() -> List[str]:
    """Names of running containers whose image looks like WAHA.

    Covers a container the seller started by hand under any name (e.g.
    ``waha``) in addition to the installer's ``ordercart-waha``.
    """
    # A literal "|||" separator (a Go template "\t" is not a real tab, and the
    # image column can be a bare image id, so match on name *or* image).
    listing = _docker_run(["docker", "ps", "--format", "{{.Names}}|||{{.Image}}"])
    if not listing:
        return []
    names: List[str] = []
    for line in listing.splitlines():
        name, _, image = line.partition("|||")
        name = name.strip()
        image = image.strip().lower()
        if not name:
            continue
        if "waha" in name.lower() or "waha" in image:
            names.append(name)
    return names


def _default_docker_inspect(container: str) -> Optional[str]:
    """Return the JSON ``docker inspect`` prints for a *usable* WAHA container.

    "Usable" means it publishes a host port we can actually reach.  A stopped
    container still answers ``docker inspect`` but has empty
    ``NetworkSettings.Ports``, so its payload would only mislead the caller —
    we skip it and keep looking.  This matters in practice: the installer's
    ``ordercart-waha`` can be sitting stopped (it failed to bind a port the
    seller's hand-run container already holds), while the running one is the
    one we must find.

    Tries the expected name first, then any WAHA container that is actually
    running — so a hand-run container under another name is still found.
    Never raises.
    """
    candidates: List[str] = []
    if container:
        candidates.append(container)
    for name in _docker_list_waha():
        if name not in candidates:
            candidates.append(name)
    seen = set()
    for name in candidates:
        if name in seen:
            continue
        seen.add(name)
        payload = _docker_inspect_name(name)
        if payload and discover_from_container(payload):
            return payload
    return None


def _default_http_get(url: str, api_key: str, timeout: float) -> Optional[int]:
    """``GET url`` with the WAHA auth header; return the HTTP status or ``None``.

    A ``401``/``403`` is a real answer (the server exists but the key is
    wrong) and is returned as-is so the caller can tell "wrong key" from
    "nothing there".  Any network error returns ``None``.
    """
    request = urllib.request.Request(
        url,
        headers={
            "X-Api-Key": api_key or "",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(getattr(response, "status", response.getcode()) or 0)
    except urllib.error.HTTPError as exc:  # a real server answered (401, 404 …)
        return int(exc.code)
    except Exception:
        return None


# ----------------------------------------------------------------------
# Parsing the docker inspect JSON
# ----------------------------------------------------------------------
def _iter_containers(inspect_json: str) -> List[Dict[str, Any]]:
    """``docker inspect`` returns a JSON array; tolerate an object too."""
    try:
        data = json.loads(inspect_json)
    except Exception:
        return []
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def _env_api_key(container: Dict[str, Any]) -> str:
    """Pull ``WAHA_API_KEY`` (or ``WHATSAPP_API_KEY``) out of the container env."""
    config = container.get("Config") or {}
    env_list = config.get("Env") or []
    for entry in env_list:
        if not isinstance(entry, str) or "=" not in entry:
            continue
        name, _, value = entry.partition("=")
        if name.strip() in ("WAHA_API_KEY", "WHATSAPP_API_KEY"):
            return value.strip()
    return ""


def _published_ports(container: Dict[str, Any]) -> List[int]:
    """The host ports the container publishes (container port 3000 preferred)."""
    network = container.get("NetworkSettings") or {}
    ports = network.get("Ports") or {}
    preferred: List[int] = []
    others: List[int] = []
    for container_port, bindings in ports.items():
        if not isinstance(bindings, list):
            continue
        for binding in bindings:
            if not isinstance(binding, dict):
                continue
            host_port = binding.get("HostPort")
            try:
                port = int(str(host_port))
            except (TypeError, ValueError):
                continue
            if str(container_port).split("/")[0] == "3000":
                preferred.append(port)
            else:
                others.append(port)
    # Docker lists the same host port once per binding IP (0.0.0.0 and ::), so
    # collapse the duplicates while keeping the preferred-port order.
    unique: List[int] = []
    for port in preferred + others:
        if port not in unique:
            unique.append(port)
    return unique


def discover_from_container(
    inspect_json: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Turn ``docker inspect`` JSON into ``{"base_url", "api_key", "ports"}``.

    Returns ``None`` when the JSON is missing/unparseable or publishes no
    host port (a container that is not running has no port bindings).
    """
    if not inspect_json:
        return None
    containers = _iter_containers(inspect_json)
    for container in containers:
        ports = _published_ports(container)
        if not ports:
            continue
        api_key = _env_api_key(container)
        base_url = f"{LOCAL_BASE_URL}{ports[0]}"
        return {"base_url": base_url, "api_key": api_key, "ports": ports}
    return None


# ----------------------------------------------------------------------
# The public entry point
# ----------------------------------------------------------------------
def detect(
    current_base_url: str = "",
    current_api_key: str = "",
    *,
    container: str = DEFAULT_CONTAINER,
    ports: Optional[List[int]] = None,
    docker_inspect: Optional[Callable[[str], Optional[str]]] = None,
    http_get: Optional[Callable[[str, str, float], Optional[int]]] = None,
    timeout: float = PROBE_TIMEOUT,
) -> Dict[str, Any]:
    """Find a reachable WAHA endpoint on this machine.

    Order of trust:

    1. The shipped container (``docker inspect``) — ground-truth port + key.
    2. The configured URL with the configured key.
    3. A short list of loopback ports with the configured key.

    Returns a dict shaped like::

        {"found": bool, "base_url": str, "api_key": str,
         "sessions": int, "source": "container" | "config" | "probe" | "",
         "error": str}

    Never raises.
    """
    inspect_fn = docker_inspect or _default_docker_inspect
    get_fn = http_get or _default_http_get

    def _result(found: bool, base_url: str, api_key: str, source: str,
                sessions: int = 0, error: str = "") -> Dict[str, Any]:
        return {
            "found": found,
            "base_url": base_url,
            "api_key": api_key,
            "sessions": sessions,
            "source": source,
            "error": error,
        }

    def _count_sessions(base_url: str, api_key: str) -> Optional[int]:
        """Return the session count when ``base_url`` answers 200, else ``None``."""
        status = get_fn(f"{base_url.rstrip('/')}/api/sessions", api_key, timeout)
        if status == 200:
            # We do not parse the body here (the probe only proves reachability);
            # the Api layer re-lists sessions through the real client for the
            # exact count.  A reachable server with zero sessions still counts.
            return 0
        return None

    # --- 1. The container we ship -------------------------------------
    try:
        inspect_json = inspect_fn(container)
    except Exception:
        inspect_json = None
    from_container = discover_from_container(inspect_json)
    if from_container:
        base_url = from_container["base_url"]
        api_key = from_container["api_key"] or current_api_key
        if _count_sessions(base_url, api_key) is not None:
            return _result(True, base_url, api_key, "container")

    # --- 2. The already-configured URL --------------------------------
    current = (current_base_url or "").strip()
    if current and _count_sessions(current, current_api_key) is not None:
        return _result(True, current, current_api_key, "config")

    # --- 3. Probe a short list of loopback ports ----------------------
    candidate_ports = list(ports) if ports is not None else list(DEFAULT_PORTS)
    # Put the port already in the config first so we do not re-order the winner.
    if current:
        for extra in candidate_ports:
            if f":{extra}" in current or current.endswith(str(extra)):
                candidate_ports.remove(extra)
                candidate_ports.insert(0, extra)
                break
    seen = set()
    for port in candidate_ports:
        base_url = f"{LOCAL_BASE_URL}{port}"
        if base_url in seen:
            continue
        seen.add(base_url)
        if _count_sessions(base_url, current_api_key) is not None:
            return _result(True, base_url, current_api_key, "probe")

    return _result(
        False, current, current_api_key, "",
        error="No WhatsApp API found on this machine. Is WAHA running?",
    )
