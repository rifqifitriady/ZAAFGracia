"""Apply against a real V6 gatewayd with its admin socket (V6a + V7, merged as PR #9).

Skipped when no gatewayd with `gatewayd status` is available (`$ZAAF_GATEWAYD`, else target/release/gatewayd).
This file is also the proof for the "Verify after V6 / V7 merge" items of the U3 constraints: the status sha is
the sha of the raw file bytes, the status and reload field names, the refused request body, the CLI flags and the
restart rules mirrored in `restart_check.py`.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import signal
import socket
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import BASE_URL, CSRF, EXAMPLE_CONFIG, FAST_HASHER, PORT, REPO_ROOT, sign_in_and_change_password
from fake_admin import cleanup, short_socket_dir

from zaaf_console.admin_client import AdminClient, AdminError
from zaaf_console.apply_file import serialise
from zaaf_console.restart_check import restart_required

START_ATTEMPTS = 5
READY_SECONDS = 30
STOP_SECONDS = 10


class Gateway:
    """A running gatewayd and the paths a test needs. `restart()` is deliberately absent: the console never restarts one."""

    def __init__(self, live: Path, socket_path: Path, process: subprocess.Popen[bytes], log: Path, address: str) -> None:
        self.live = live
        self.socket_path = socket_path
        self.process = process
        self.log = log
        self.address = address

    def admin(self) -> AdminClient:
        return AdminClient(self.socket_path)

    def status(self) -> dict[str, Any]:
        response = asyncio.run(self.admin().status())
        assert response.status == 200
        return response.body

    def reload(self):
        return asyncio.run(self.admin().reload())


@pytest.fixture
def gatewayd_bin() -> Path:
    """Shadows the conftest fixture: a missing or pre-V6 binary skips this module instead of failing it."""
    path = Path(os.environ.get("ZAAF_GATEWAYD", REPO_ROOT / "target" / "release" / "gatewayd"))
    if not path.is_file():
        pytest.skip("needs a V6 gatewayd with the admin socket (set ZAAF_GATEWAYD)")
    probe = subprocess.run([str(path), "status", "--help"], capture_output=True, timeout=10)
    if probe.returncode != 0:
        pytest.skip("needs a V6 gatewayd with the admin socket")
    return path


def _free_port(host: str) -> int:
    # gatewayd refuses listener port 0 (INVALID_ADDRESS), so the port has to be chosen first. The race between
    # this close and gatewayd's bind is covered by the start retry below (LISTENER_UNAVAILABLE exits at once).
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family) as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


def _listener_address(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


async def _wait_ready(path: Path, process: subprocess.Popen[bytes], deadline: float) -> bool:
    """True once /health/ready answers 200; False when the process exited first."""
    client = AdminClient(path)
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            if (await client.ready()).status == 200:
                return True
        except AdminError:
            pass
        await asyncio.sleep(0.1)
    raise AssertionError("gatewayd did not become ready")


def _stop(process: subprocess.Popen[bytes]) -> None:
    """SIGINT stops gatewayd at once; SIGTERM would drain for the 55 s grace period. Kill if it still lingers."""
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
        try:
            process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(10)


@pytest.fixture
def start_gateway(gatewayd_bin: Path, tmp_path: Path) -> Iterator[Callable[..., Gateway]]:
    started: list[tuple[subprocess.Popen[bytes], Path, object]] = []

    def start(host: str = "127.0.0.1") -> Gateway:
        sockdir = short_socket_dir()
        managed = tmp_path / f"managed-{len(started)}"
        managed.mkdir()
        live = managed / "gateway.json"
        log_path = tmp_path / f"gatewayd-{len(started)}.log"
        last = ""
        for _attempt in range(START_ATTEMPTS):
            address = _listener_address(host, _free_port(host))
            config = json.loads(EXAMPLE_CONFIG.read_text())
            config["spec"]["listeners"][0]["address"] = address
            config["spec"]["admin"] = {"socket_path": str(sockdir / "admin.sock")}
            config["spec"]["telemetry"]["metrics_address"] = "127.0.0.1:0"  # the metrics endpoint accepts port 0
            live.write_bytes(serialise(config))
            (sockdir / "admin.sock").unlink(missing_ok=True)
            log = log_path.open("wb")
            process = subprocess.Popen(
                [str(gatewayd_bin), "serve", f"--config={live}"], stdout=subprocess.DEVNULL, stderr=log
            )
            started.append((process, sockdir, log))
            if asyncio.run(_wait_ready(sockdir / "admin.sock", process, time.monotonic() + READY_SECONDS)):
                return Gateway(live, sockdir / "admin.sock", process, log_path, address)
            last = log_path.read_text(errors="replace")  # exited before it was ready: most likely LISTENER_UNAVAILABLE
        raise AssertionError(f"gatewayd did not start after {START_ATTEMPTS} attempts: {last}")

    try:
        yield start
    finally:
        for process, sockdir, log in started:
            _stop(process)
            log.close()  # type: ignore[attr-defined]
            cleanup(sockdir)


@pytest.fixture
def real_gateway(start_gateway) -> Gateway:
    return start_gateway()


@pytest.fixture
def console(real_gateway: Gateway, gatewayd_bin: Path, tmp_path: Path, clock):
    from fastapi.testclient import TestClient

    from zaaf_console.app import Settings, create_app
    from zaaf_console.drafts import load_base

    live = real_gateway.live
    settings = Settings(
        config_path=live,
        base=load_base(live),
        gatewayd=gatewayd_bin,
        state_dir=tmp_path / "state",
        port=PORT,
        static_dir=None,
        admin_socket=real_gateway.socket_path,
    )
    client = TestClient(create_app(settings, hasher=FAST_HASHER, clock=clock), base_url=BASE_URL)
    sign_in_and_change_password(client)
    try:
        yield client, live
    finally:
        client.app.state.services.apply.applier.close()


def _put_draft(client, mutate: Callable[[dict], None]) -> str:
    current = client.get("/api/console/draft").json()
    document = copy.deepcopy(current["draft"])
    mutate(document)
    put = client.put("/api/console/draft", content=json.dumps(document), headers={**CSRF, "If-Match": f'"{current["version"]}"'})
    assert put.status_code == 200, put.text
    return put.json()["version"]


def _apply(client, mutate: Callable[[dict], None], **body):
    version = _put_draft(client, mutate)
    return client.post(
        "/api/console/apply",
        json={"operation_id": str(uuid.uuid4()), "draft_version": version, **body},
        headers={**CSRF, "If-Match": f'"{version}"'},
    )


def _rollback(client, history_id: str, seq: int):
    return client.post(
        "/api/console/rollback",
        json={"operation_id": str(uuid.uuid4()), "history_id": history_id},
        headers={**CSRF, "If-Match": f'"{seq}"'},
    )


def _rename_route(document: dict) -> None:
    document["spec"]["routes"][0]["id"] = "renamed-route"


def _raw(socket_path: Path, request: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(str(socket_path))
        sock.sendall(request)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    headers = {line.split(":", 1)[0].lower(): line.split(":", 1)[1].strip() for line in lines[1:]}
    return int(lines[0].split()[1]), headers, body


# --- Verify after V6 / V7 merge, items 1 to 5 (blocking item 1) -------------------------------------------------


def test_status_sha_is_the_raw_file_sha(console, real_gateway: Gateway) -> None:
    client, live = console
    runtime = client.get("/api/console/runtime").json()["runtime"]
    assert runtime["status"]["config_sha256"] == hashlib.sha256(live.read_bytes()).hexdigest()  # blocking item 1
    assert real_gateway.status()["config_sha256"] == runtime["status"]["config_sha256"]


def test_the_status_and_reload_field_names_are_the_ones_the_console_reads(console, real_gateway: Gateway) -> None:
    client, live = console
    status = real_gateway.status()
    assert set(status) == {
        "version", "generation", "config_sha256", "activated_at_ms", "ready", "shutting_down", "listeners",
        "retained_generations", "last_reload", "capabilities", "upstream_health", "managed", "python_plugins",
        "cache", "credentials",
    }  # fmt: skip
    assert status["python_plugins"] == []  # no plugin servers configured
    assert status["credentials"] == []  # standalone: key sets exist only on managed nodes
    assert status["managed"] is None  # standalone: no control plane (C2)
    assert status["ready"] is True and status["shutting_down"] is False and status["last_reload"] is None
    assert {"reload"} <= set(status["capabilities"])
    ready = asyncio.run(real_gateway.admin().ready())
    assert ready.status == 200 and ready.body == {"ready": True}

    reload = real_gateway.reload()  # a reload of the same bytes: a new generation, changed false
    assert reload.status == 200
    assert set(reload.body) == {"generation", "previous", "changed", "warnings"}
    assert reload.body["generation"] == reload.body["previous"] + 1 and reload.body["changed"] is False
    assert reload.body["warnings"] == []
    after = real_gateway.status()
    assert after["generation"] == reload.body["generation"]
    assert set(after["last_reload"]) == {"at_ms", "trigger", "result", "problems"}
    for generation in after["retained_generations"]:
        assert set(generation) == {"generation", "pinned", "draining"}

    # And through the console: the runtime snapshot carries exactly these status fields.
    snapshot = client.get("/api/console/runtime").json()["runtime"]
    assert snapshot["reachable"] is True and snapshot["ready"] is True
    assert snapshot["status"]["generation"] == after["generation"]
    assert snapshot["status"]["last_reload"]["result"] == after["last_reload"]["result"]


def test_reload_problem_bodies_have_the_documented_shape(real_gateway: Gateway) -> None:
    config = json.loads(real_gateway.live.read_text())
    config["spec"]["listeners"][0]["address"] = _listener_address("127.0.0.1", _free_port("127.0.0.1"))
    real_gateway.live.write_bytes(serialise(config))
    restart = real_gateway.reload()
    assert restart.status == 409 and restart.body["code"] == "RESTART_REQUIRED"
    assert set(restart.body) >= {"type", "title", "status", "code", "request_id", "errors"}
    assert restart.body["errors"] and set(restart.body["errors"][0]) == {"code", "pointer", "message"}
    assert restart.body["errors"][0]["pointer"] == "/spec/listeners/0/address"

    config = json.loads(EXAMPLE_CONFIG.read_text())
    config["spec"]["listeners"][0]["address"] = real_gateway.address
    config["spec"]["admin"] = json.loads(real_gateway.live.read_text())["spec"]["admin"]
    config["spec"]["routes"][0]["listener_id"] = "no-such-listener"
    real_gateway.live.write_bytes(serialise(config))
    invalid = real_gateway.reload()
    assert invalid.status == 422 and invalid.body["code"] == "CONFIG_INVALID"
    assert invalid.body["errors"] and set(invalid.body["errors"][0]) == {"code", "pointer", "message"}
    assert real_gateway.status()["generation"] == 1  # neither answer published anything


def test_the_admin_server_refuses_a_request_body(real_gateway: Gateway) -> None:
    status, _, body = _raw(real_gateway.socket_path, b"POST /v1/reload HTTP/1.1\r\ncontent-length: 3\r\nconnection: close\r\n\r\nabc")
    assert status == 400 and json.loads(body)["code"] == "body_not_allowed"
    status, _, body = _raw(
        real_gateway.socket_path,
        b"POST /v1/reload HTTP/1.1\r\ntransfer-encoding: chunked\r\nconnection: close\r\n\r\n3\r\nabc\r\n0\r\n\r\n",
    )
    assert status == 400 and json.loads(body)["code"] == "body_not_allowed"
    assert real_gateway.status()["generation"] == 1  # neither request reloaded anything
    # The console client always sends `Content-Length: 0`, and the same reload then goes through.
    assert real_gateway.reload().status == 200


def test_the_cli_flags_the_console_relies_on(gatewayd_bin: Path, real_gateway: Gateway) -> None:
    assert subprocess.run([str(gatewayd_bin), "status", "--help"], capture_output=True).returncode == 0
    serve_help = subprocess.run([str(gatewayd_bin), "serve", "--help"], capture_output=True, text=True).stdout
    assert "--config" in serve_help
    check = subprocess.run([str(gatewayd_bin), "check", "--config", str(real_gateway.live)], capture_output=True)
    assert check.returncode == 0
    cli = subprocess.run(
        [str(gatewayd_bin), "status", "--socket", str(real_gateway.socket_path), "--output", "json"], capture_output=True, text=True
    )
    assert cli.returncode == 0 and json.loads(cli.stdout)["config_sha256"] == real_gateway.status()["config_sha256"]


# --- Verify item 6: restart_check.py against the real reload --------------------------------------------------------


def _differential(gateway: Gateway, cases: dict[str, Callable[[dict], None]]) -> dict[str, str]:
    """Writes each candidate, asks the real gatewayd to reload it and compares its RESTART_REQUIRED pointers with
    `restart_check.restart_required`. Returns what the gateway said per case ("hot", "restart" or "invalid")."""
    base = json.loads(gateway.live.read_text())
    base_bytes = gateway.live.read_bytes()
    verdicts: dict[str, str] = {}
    for name, mutate in cases.items():
        candidate = copy.deepcopy(base)
        mutate(candidate)
        gateway.live.write_bytes(serialise(candidate))
        answer = gateway.reload()
        mirrored = [problem["pointer"] for problem in restart_required(base, candidate)]
        if answer.status == 200:
            verdicts[name] = "hot"
            assert mirrored == [], f"{name}: the gateway reloaded it in place, restart_check wants a restart"
            gateway.live.write_bytes(base_bytes)  # back to the base so every case starts from the same active config
            assert gateway.reload().status == 200
        elif answer.status == 409 and answer.body["code"] == "RESTART_REQUIRED":
            verdicts[name] = "restart"
            assert [e["pointer"] for e in answer.body["errors"]] == mirrored, name
        else:
            verdicts[name] = "invalid"  # not a candidate `gatewayd check` would pass: nothing to compare
    gateway.live.write_bytes(base_bytes)
    return verdicts


def _tls(document: dict) -> None:
    listener = document["spec"]["listeners"][0]
    listener["protocol"] = "HTTPS"
    listener["tls"] = {"certificate_file": "/etc/gateway/a.pem", "private_key_file": "/etc/gateway/a.key"}


def test_restart_check_agrees_with_the_real_reload(real_gateway: Gateway) -> None:
    def other_port(document: dict) -> None:
        document["spec"]["listeners"][0]["address"] = _listener_address("127.0.0.1", _free_port("127.0.0.1"))

    def rename_listener(document: dict) -> None:
        document["spec"]["listeners"][0]["id"] = "renamed"
        document["spec"]["routes"][0]["listener_id"] = "renamed"

    def add_listener(document: dict) -> None:
        second = copy.deepcopy(document["spec"]["listeners"][0])
        second.update(id="second", address=_listener_address("127.0.0.1", _free_port("127.0.0.1")))
        document["spec"]["listeners"].append(second)

    def set_in(*path: str, value: Any) -> Callable[[dict], None]:
        def mutate(document: dict) -> None:
            target = document
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value

        return mutate

    def everything(document: dict) -> None:
        other_port(document)
        document["spec"]["listeners"][0]["http2"] = True
        document["spec"]["admin"]["socket_path"] = "/run/other/admin.sock"
        document["spec"]["telemetry"]["metrics_address"] = "127.0.0.1:19090"

    cases = {
        "nothing": lambda document: None,
        "idle timeout": set_in("spec", "timeouts", "idle_ms", value=12345),
        "log level": set_in("spec", "telemetry", "log_level", value="debug"),
        "limits": set_in("spec", "limits", "max_in_flight", value=7),
        "route path": lambda document: document["spec"]["routes"][0]["matches"][0]["path"].update(value="/v2"),
        "backend endpoint": lambda document: document["spec"]["backends"][0]["endpoints"][0].update(address="127.0.0.1:9001"),
        "listener address": other_port,
        "listener id": rename_listener,
        "listener protocol and tls": _tls,
        "listener http2": lambda document: document["spec"]["listeners"][0].update(http2=True),
        "second listener": add_listener,
        "admin socket path": set_in("spec", "admin", "socket_path", value="/run/other/admin.sock"),
        "metrics address": set_in("spec", "telemetry", "metrics_address", value="127.0.0.1:19090"),
        "all restart fields at once": everything,
        "listener client_ip": lambda document: document["spec"]["listeners"][0].update(
            client_ip={"trusted_proxies": ["10.0.0.0/8"], "max_hops": 2}),
    }  # fmt: skip
    verdicts = _differential(real_gateway, cases)
    assert {name for name, verdict in verdicts.items() if verdict == "invalid"} == set(), verdicts
    assert verdicts["nothing"] == verdicts["idle timeout"] == verdicts["route path"] == "hot"
    assert verdicts["listener client_ip"] == "hot"
    assert verdicts["listener protocol and tls"] == verdicts["admin socket path"] == verdicts["metrics address"] == "restart"
    assert real_gateway.status()["generation"] >= 1 and real_gateway.process.poll() is None


@pytest.mark.skipif(not socket.has_ipv6, reason="needs IPv6 loopback")
def test_restart_check_reads_an_ipv6_address_like_rust(start_gateway) -> None:
    try:
        gateway = start_gateway("::1")
    except (OSError, AssertionError) as error:
        pytest.skip(f"no usable IPv6 loopback: {error}")
    host, _, port = gateway.address.rpartition(":")
    same = {"spelled out": lambda document: document["spec"]["listeners"][0].update(address=f"[0:0:0:0:0:0:0:1]:{port}"),
            "compressed zero": lambda document: document["spec"]["listeners"][0].update(address=f"[0::1]:{port}"),
            "another port": lambda document: document["spec"]["listeners"][0].update(
                address=_listener_address("::1", _free_port("::1")))}  # fmt: skip
    verdicts = _differential(gateway, same)
    assert verdicts == {"spelled out": "hot", "compressed zero": "hot", "another port": "restart"}
    assert host == "[::1]"


# --- U3a end to end -----------------------------------------------------------------------------------------------


def test_apply_against_real_gatewayd_is_active(console, real_gateway: Gateway) -> None:
    client, live = console
    before = real_gateway.status()
    result = _apply(client, _rename_route).json()
    assert result["state"] == "active" and result["file_reverted"] is False
    after = real_gateway.status()
    assert after["generation"] == before["generation"] + 1
    assert after["config_sha256"] == result["sha256"] == hashlib.sha256(live.read_bytes()).hexdigest()
    assert after["last_reload"]["result"] == "ok" and after["last_reload"]["trigger"] == "admin"
    assert json.loads(live.read_bytes())["spec"]["routes"][0]["id"] == "renamed-route"
    runtime = client.get("/api/console/runtime").json()
    assert runtime["runtime"]["status"]["config_sha256"] == result["sha256"]
    assert runtime["runtime"]["flags"]["in_sync"] is True
    assert client.get("/api/console/draft").json()["base"]["spec"]["routes"][0]["id"] == "renamed-route"


def _edge(document: dict) -> None:
    """E1a: listener `client_ip` and the `ip_access` and `cors` policies on the example route."""
    document["spec"]["listeners"][0]["client_ip"] = {"trusted_proxies": ["192.0.2.0/24"]}
    document["spec"]["policies"] += [
        {"id": "office-only", "kind": "ip_access", "allow": ["127.0.0.0/8", "::1"]},
        {"id": "web-app", "kind": "cors", "allow_origins": ["https://app.example.com"], "allow_methods": ["GET", "POST"]},
    ]
    document["spec"]["routes"][0]["policy_ids"] = ["office-only", "web-app", "ip-limit"]


def test_apply_edge_policies_against_real_gatewayd(console, real_gateway: Gateway) -> None:
    client, live = console
    before = real_gateway.status()
    assert {"client_ip", "ip_access", "cors"} <= set(before["capabilities"])
    result = _apply(client, _edge).json()
    assert result["state"] == "active" and result["file_reverted"] is False
    after = real_gateway.status()
    assert after["generation"] == before["generation"] + 1
    assert json.loads(live.read_bytes())["spec"]["listeners"][0]["client_ip"] == {"trusted_proxies": ["192.0.2.0/24"]}
    # The new generation answers a preflight itself (the example backend is not running).
    host, _, port = real_gateway.address.rpartition(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(
            b"OPTIONS /api/orders HTTP/1.1\r\nhost: api.localhost\r\norigin: https://app.example.com\r\n"
            b"access-control-request-method: POST\r\nconnection: close\r\n\r\n"
        )
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head = data.split(b"\r\n\r\n", 1)[0].decode().lower()
    assert head.startswith("http/1.1 204"), head
    assert "access-control-allow-origin: https://app.example.com" in head


def _filters(document: dict) -> None:
    """E1b: a bounded rewrite and header and query changes on the example route."""
    document["spec"]["routes"][0]["filters"] = [
        {"type": "url_rewrite", "path": {"type": "replace_prefix_match", "value": "/orders"}},
        {"type": "request_header_modifier", "set": [{"name": "x-api-version", "value": "1"}]},
        {"type": "request_query_modifier", "set": [{"name": "via", "value": "gateway"}]},
    ]


def test_apply_route_filters_against_real_gatewayd(console, real_gateway: Gateway) -> None:
    client, live = console
    before = real_gateway.status()
    assert "route_filters" in before["capabilities"]
    result = _apply(client, _filters).json()
    assert result["state"] == "active" and result["file_reverted"] is False
    after = real_gateway.status()
    assert after["generation"] == before["generation"] + 1
    assert after["config_sha256"] == result["sha256"]
    assert json.loads(live.read_bytes())["spec"]["routes"][0]["filters"][0]["type"] == "url_rewrite"


def test_prepare_rejection_restores_the_file(console, real_gateway: Gateway, tmp_path: Path) -> None:
    client, live = console
    before = live.read_bytes()
    generation = real_gateway.status()["generation"]

    def bad_ca(document: dict) -> None:
        # `check` accepts the shape; the runtime fails reading the file, so the reload is rejected.
        backend = document["spec"]["backends"][0]
        backend["tls"] = {"enabled": True, "server_name": "upstream.test", "ca_file": str(tmp_path / "missing-ca.pem")}

    response = _apply(client, bad_ca)
    result = response.json()
    assert response.status_code == 200, result  # written once, so 200 and `state` is the truth
    assert result["state"] == "rejected" and result["code"] == "CONFIG_INVALID" and result["file_reverted"] is True
    assert live.read_bytes() == before
    status = real_gateway.status()
    assert status["generation"] == generation and status["config_sha256"] == hashlib.sha256(before).hexdigest()
    assert status["last_reload"]["result"] != "ok"
    assert [r["state"] for r in client.get("/api/console/activity").json()["records"]][:1] == ["rejected"]


def test_restart_required_is_blocked(console, real_gateway: Gateway) -> None:
    client, live = console
    before = live.read_bytes()

    def new_listener_port(document: dict) -> None:
        document["spec"]["listeners"][0]["address"] = _listener_address("127.0.0.1", _free_port("127.0.0.1"))

    response = _apply(client, new_listener_port)
    assert response.status_code == 409 and response.json()["code"] == "RESTART_REQUIRED"
    assert [e["pointer"] for e in response.json()["errors"]] == ["/spec/listeners/0/address"]
    assert live.read_bytes() == before and real_gateway.status()["generation"] == 1


def test_an_acknowledged_restart_change_is_written_and_left_pending(console, real_gateway: Gateway) -> None:
    client, live = console

    def new_listener_port(document: dict) -> None:
        document["spec"]["listeners"][0]["address"] = _listener_address("127.0.0.1", _free_port("127.0.0.1"))

    result = _apply(client, new_listener_port, acknowledge="restart_pending").json()
    assert result["state"] == "restart_pending"
    assert hashlib.sha256(live.read_bytes()).hexdigest() == result["sha256"]
    status = real_gateway.status()
    assert status["config_sha256"] != result["sha256"] and status["generation"] == 1  # still the old runtime
    runtime = client.get("/api/console/runtime").json()
    assert runtime["apply"] == {"enabled": False, "reason": "restart_pending"}
    assert real_gateway.process.poll() is None  # the console never restarts the gateway


def test_rollback_restores_the_previous_revision(console, real_gateway: Gateway) -> None:
    client, live = console
    original = live.read_bytes()
    assert _apply(client, _rename_route).json()["state"] == "active"
    history = client.get("/api/console/history").json()
    previous = next(entry for entry in history["entries"] if not entry["current"])
    assert previous["sha256"] == hashlib.sha256(original).hexdigest()
    response = _rollback(client, previous["history_id"], history["applied_seq"])
    result = response.json()
    assert response.status_code == 200 and result["state"] == "active" and result["kind"] == "rollback"
    assert live.read_bytes() == original
    status = real_gateway.status()
    assert status["generation"] == 3  # a new generation, never a downgrade
    assert status["config_sha256"] == hashlib.sha256(original).hexdigest()
    assert client.get("/api/console/runtime").json()["runtime"]["flags"]["in_sync"] is True
