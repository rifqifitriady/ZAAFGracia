from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from fake_kube import FakeKube
from tls_material import make_ca, server_context

from gateway_controller import main as main_module
from gateway_controller.controller import TaskDied
from gateway_controller.kube import GATEWAY_CLASSES, GATEWAYS, ApiUnavailable
from gateway_controller.main import EXIT_FAILED, EXIT_OK, EXIT_USAGE, build_client, main
from gateway_controller.settings import parse_settings

LEASES_C = "/apis/coordination.k8s.io/v1/leases"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def write_config(path: Path, **changes: object) -> Path:
    document = {"cluster_id": "t", "namespace": "gateway-system", "watch_namespaces": ["gateway-system"], "health": {"address": "127.0.0.1:0"}}
    document.update(changes)
    path.write_text(json.dumps(document))
    return path


def test_check_accepts_a_good_file_and_names_the_key_of_a_bad_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check", "--config", str(write_config(tmp_path / "ok.json"))]) == EXIT_OK
    assert capsys.readouterr().out == "config ok\n"
    assert main(["check", "--config", str(write_config(tmp_path / "bad.json", cluster_id="SECRET-MARKER"))]) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "cluster_id" in err and "SECRET-MARKER" not in err


def test_arguments_are_checked(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == EXIT_USAGE
    assert main(["run"]) == EXIT_USAGE
    assert main(["--version"]) == EXIT_OK
    assert "gateway-controller 0.1.0" in capsys.readouterr().out


def test_run_outside_a_cluster_without_an_api_server_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    assert main(["run", "--config", str(write_config(tmp_path / "c.json"))]) == EXIT_USAGE
    assert "kube.token_file" in capsys.readouterr().err


async def http_get(port: int, path: str) -> str:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET {path} HTTP/1.1\r\n\r\n".encode())
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return raw.decode()


def test_the_process_serves_and_exits_0_with_the_lease_released_on_sigterm_and_never_prints_the_token(tmp_path: Path) -> None:
    """The real entry point as a subprocess against the fake server: ready, leading, then SIGTERM.
    The service account token is generated for this run, and the API server's own error text echoes it."""

    async def main() -> None:
        fake = FakeKube()
        await fake.start()
        fake.apply(LEASES_C, {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": {"name": "zaaf-gracia-controller", "namespace": "gateway-system"}, "spec": {}})
        fake.apply("/apis/gateway.networking.k8s.io/v1/gatewayclasses", {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": {"name": "rust-gateway"}, "spec": {"controllerName": "gateway.example.org/controller"}})
        token_value = secrets.token_urlsafe(32)
        assert len(token_value) >= 40
        fake.message = f"forbidden: the token {token_value} may not list this"
        fake.fail("GET", "/apis/gateway.networking.k8s.io/v1/gatewayclasses", 403, "Forbidden", count=2)  # the error path runs with the token in the server's text
        token = tmp_path / "token"
        token.write_text(token_value)
        port = free_port()
        config = write_config(tmp_path / "c.json", kube={"api_server": fake.url, "token_file": str(token), "ca_file": None}, health={"address": f"127.0.0.1:{port}"})
        process = subprocess.Popen([sys.executable, "-m", "gateway_controller", "run", "--config", str(config)], stderr=subprocess.PIPE, env={**os.environ, "POD_NAME": "pod-x"})
        try:
            deadline = asyncio.get_running_loop().time() + 30
            lease = lambda: fake.get_object(LEASES_C, "gateway-system", "zaaf-gracia-controller")["spec"].get("holderIdentity", "")  # noqa: E731
            while not lease().startswith("pod-x_"):
                assert process.poll() is None and asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.05)
            served = await http_get(port, "/metrics") + await http_get(port, "/health/ready") + await http_get(port, "/health/live")
            assert "gateway_controller_leader 1" in served
            process.send_signal(signal.SIGTERM)
            code = await asyncio.to_thread(process.wait, 15)
            assert code == EXIT_OK
            assert lease() == ""
            assert process.stderr is not None
            output = process.stderr.read().decode()
            process.stderr.close()
            logs = [json.loads(line) for line in output.splitlines()]
            events = [line["event"] for line in logs]
            assert events[0] == "config_loaded" and "leader_acquired" in events and "leader_released" in events and events[-1] == "controller_stopped"
            assert "watch_restarted" in events  # the 403 was seen and survived
            assert token_value not in output and token_value not in served  # the token is in no log line, no metric and no probe answer
        finally:
            if process.poll() is None:
                process.kill()
            await fake.stop()

    asyncio.run(main())


def test_the_process_stops_with_an_error_when_an_internal_task_dies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def dies(settings: object) -> None:
        raise TaskDied("informer-gateways-gateway-system")

    monkeypatch.setattr(main_module, "_serve", dies)
    token = tmp_path / "token"
    token.write_text("x")
    config = write_config(tmp_path / "c.json", kube={"api_server": "http://127.0.0.1:1", "token_file": str(token), "ca_file": None})
    assert main(["run", "--config", str(config)]) == EXIT_FAILED
    assert "task_died: informer-gateways-gateway-system" in capsys.readouterr().err


def test_the_process_turns_core_dumps_off() -> None:
    code = (
        "import resource, sys, ctypes\n"
        "from gateway_controller.main import harden_process\n"
        "harden_process()\n"
        "dumpable = ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) if sys.platform == 'linux' else 0\n"  # PR_GET_DUMPABLE
        "print(resource.getrlimit(resource.RLIMIT_CORE), dumpable)\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "(0, 0) 0"


def https_settings(url: str, ca_file: Path, token_file: Path, namespaces: list[str] | None = None):  # type: ignore[no-untyped-def]
    return parse_settings({"cluster_id": "t", "namespace": "gateway-system", "watch_namespaces": namespaces or ["gateway-system"], "kube": {"api_server": url, "token_file": str(token_file), "ca_file": str(ca_file)}})


def test_the_client_the_process_builds_verifies_the_api_server_against_the_pods_ca(tmp_path: Path) -> None:
    async def main() -> None:
        good, other = make_ca(tmp_path, "good"), make_ca(tmp_path, "other")
        fake = FakeKube()
        await fake.start(server_context(tmp_path, good))
        token = tmp_path / "token"
        token.write_text(secrets.token_urlsafe(32))
        trusting, stranger = build_client(https_settings(fake.url, good.cert, token)), build_client(https_settings(fake.url, other.cert, token))
        try:
            assert (await trusting.list(GATEWAY_CLASSES)).items == []
            with pytest.raises(ApiUnavailable) as caught:
                await stranger.list(GATEWAY_CLASSES)
            assert caught.value.reason == "connect"
            assert len(fake.requests) == 1  # the stranger's handshake failed: nothing was sent, the token included
        finally:
            await trusting.aclose()
            await stranger.aclose()
            await fake.stop()

    asyncio.run(main())


def test_the_client_the_process_builds_has_a_connection_for_every_informer(tmp_path: Path) -> None:
    """The default pool of the HTTP library holds 100 connections; 100 namespaces and the class informer need 101 watches at once."""

    async def main() -> None:
        fake = FakeKube()
        await fake.start()
        fake.watch_cap = 30
        token = tmp_path / "token"
        token.write_text(secrets.token_urlsafe(32))
        namespaces = [f"ns{index}" for index in range(100)]
        settings = parse_settings({"cluster_id": "t", "namespace": "gateway-system", "watch_namespaces": namespaces, "kube": {"api_server": fake.url, "token_file": str(token), "ca_file": None}})
        client = build_client(settings)

        async def watch(namespace: str) -> None:
            async for _ in client.watch(GATEWAYS.at(namespace), resource_version="1", timeout_seconds=55):
                pass

        tasks = [asyncio.create_task(watch(namespace)) for namespace in namespaces] + [asyncio.create_task(watch("gateway-system"))]
        try:
            deadline = asyncio.get_running_loop().time() + 30
            while len(fake.watchers) < 101:
                assert asyncio.get_running_loop().time() < deadline, f"only {len(fake.watchers)} of 101 watches were accepted"
                await asyncio.sleep(0.05)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await client.aclose()
            await fake.stop()

    asyncio.run(main())


def test_an_invalid_ca_file_exits_2_for_check_and_for_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    token = tmp_path / "token"
    token.write_text("t")
    ca = tmp_path / "ca.crt"
    ca.write_text("not a certificate")
    config = write_config(tmp_path / "c.json", kube={"api_server": "https://127.0.0.1:1", "token_file": str(token), "ca_file": str(ca)})
    for command in ("check", "run"):
        assert main([command, "--config", str(config)]) == EXIT_USAGE
        err = capsys.readouterr().err
        assert "kube.ca_file: must be a file of PEM certificates" in err and "Traceback" not in err
