from __future__ import annotations

import json
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from zaaf_console_managed import cli
from zaaf_console_managed.cli import main, run_serve
from zaaf_console_managed.settings import load_settings

LOG_FIELDS = {"ts", "level", "event", "request_id", "upstream_request_id", "method", "route", "status", "duration_ms",
              "subject", "set_id", "code", "reason"}


def write_config(tmp_path: Path, **overrides: Any) -> Path:
    static = tmp_path / "dist"
    static.mkdir(exist_ok=True)
    (static / "index.html").write_text("<!doctype html><title>console</title>")
    document: dict[str, Any] = {
        "listen": {"address": "127.0.0.1:18480"},
        "public_origin": "http://127.0.0.1:18480",
        "control_plane": {"url": "http://127.0.0.1:9"},
        "oidc": {"issuer": "https://idp.invalid/realms/zaaf", "client_id": "zaaf-console"},
        "static_dir": str(static),
    }
    document.update(overrides)
    path = tmp_path / "console.json"
    path.write_text(json.dumps(document))
    return path


def test_help_is_exit_0_and_missing_or_wrong_arguments_are_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    assert "serve" in capsys.readouterr().out
    assert main([]) == 2
    assert main(["serve"]) == 2
    assert main(["serve", "--config", "x", "--bogus"]) == 2
    assert main(["start", "--config", "x"]) == 2
    capsys.readouterr()


def test_config_problems_are_exit_2_and_never_echo_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["serve", "--config", str(tmp_path / "missing.json")]) == 2
    path = write_config(tmp_path, public_origin="http://console.example.com:SECRETISH")
    assert main(["serve", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    assert "zaaf-console-managed: error:" in err and "SECRETISH" not in err


def test_an_unusable_file_is_exit_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = write_config(tmp_path, static_dir=str(tmp_path / "nothing-here"))
    assert main(["serve", "--config", str(path)]) == 3
    err = capsys.readouterr().err
    assert "static_dir" in err and "zaaf-console-managed: error:" in err


def test_a_secret_file_that_goes_away_after_the_check_is_exit_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = tmp_path / "secret"
    secret.write_text("s3cret\n")
    secret.chmod(0o600)
    settings = load_settings(write_config(tmp_path, oidc={"issuer": "https://idp.invalid/realms/zaaf", "client_id": "zaaf-console",
                                                          "client_secret_file": str(secret)}))
    secret.unlink()
    monkeypatch.setattr("uvicorn.Server", lambda *args, **kwargs: pytest.fail("the server must not start"))
    assert run_serve(settings) == 3
    err = capsys.readouterr().err
    assert "oidc.client_secret_file" in err and "s3cret" not in err


def fake_uvicorn(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any]) -> None:
    """Record what the serve command builds uvicorn with, and do not start a server."""
    class FakeConfig:
        ssl = None

        def __init__(self, app: Any, **kwargs: Any) -> None:
            seen.update(app=app, **kwargs)

        def load(self) -> None:
            pass

    class FakeServer:
        def __init__(self, config: Any) -> None:
            pass

        def run(self) -> None:
            pass

    monkeypatch.setattr("uvicorn.Config", FakeConfig)
    monkeypatch.setattr("uvicorn.Server", FakeServer)


def test_serve_hands_the_settings_to_uvicorn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    fake_uvicorn(monkeypatch, seen)
    assert main(["serve", "--config", str(write_config(tmp_path))]) == 0
    assert (seen["host"], seen["port"]) == ("127.0.0.1", 18480)
    assert seen["log_config"] is None and seen["access_log"] is False and seen["proxy_headers"] is False and seen["server_header"] is False
    assert seen["ssl_certfile"] is None and seen["ssl_keyfile"] is None and seen["ws"] == "none"
    assert seen["http"] == "h11" and seen["lifespan"] == "on"
    assert seen["app"].state.services.settings.public_origin == "http://127.0.0.1:18480"
    assert cli.EXIT_OK == 0


def test_serve_hands_over_the_hardening_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    fake_uvicorn(monkeypatch, seen)
    assert main(["serve", "--config", str(write_config(tmp_path))]) == 0
    # One process, no reload: the sessions live in this process, so a second worker would sign half the users out.
    assert seen["workers"] == 1 and seen["reload"] is False
    assert seen["timeout_keep_alive"] == 5
    assert seen["limit_concurrency"] == 256
    assert seen["h11_max_incomplete_event_size"] == 16_384
    assert seen["timeout_graceful_shutdown"] == 25
    assert seen["backlog"] == 128
    assert seen["ssl_version"] == ssl.PROTOCOL_TLS_SERVER


def test_the_numbers_relate_to_each_other_the_way_the_docs_say() -> None:
    # Single digits: after a 408 or a 400 for an unfinished body the connection lingers until this fires.
    assert 1 <= cli.TIMEOUT_KEEP_ALIVE <= 9
    # Connections count against the limit, not only requests: it must sit well above the 64 forwarder calls
    # plus health probes, static files and idle keep-alive connections, and below a common 1024 descriptor limit.
    assert 4 * 64 <= cli.LIMIT_CONCURRENCY <= 512
    # In-flight calls get their longest deadline (20 s for validate, publish and rollback) before they are cut,
    # and the whole stop ends before the 30 s that systemd units and Kubernetes pods are told to allow.
    assert 20 < cli.TIMEOUT_GRACEFUL_SHUTDOWN < cli.STOP_TIMEOUT_SECONDS == 30
    assert cli.BACKLOG < 2048  # uvicorn's default: a queue of thousands only delays the refusal of a flood
    assert cli.H11_MAX_INCOMPLETE_EVENT_SIZE <= 65_536


def test_the_tls_floor_is_1_2_for_the_context_uvicorn_builds(tmp_path: Path, test_ca: Any) -> None:
    issued = test_ca.issue("console", ["127.0.0.1"])
    settings = load_settings(write_config(tmp_path, listen={"address": "127.0.0.1:18480", "tls_cert_file": str(issued.cert_file),
                                                            "tls_key_file": str(issued.key_file)}))
    config = cli.server_config(lambda *_: None, settings)
    assert config.ssl is not None
    assert config.ssl.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_a_tls_listener_hands_over_the_certificate_and_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_ca: Any) -> None:
    issued = test_ca.issue("console", ["127.0.0.1"])
    seen: dict[str, Any] = {}
    fake_uvicorn(monkeypatch, seen)
    config = write_config(tmp_path, listen={"address": "127.0.0.1:18480", "tls_cert_file": str(issued.cert_file),
                                             "tls_key_file": str(issued.key_file)})
    assert main(["serve", "--config", str(config)]) == 0
    assert (seen["ssl_certfile"], seen["ssl_keyfile"]) == (str(issued.cert_file), str(issued.key_file))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def fetch(url: str) -> Any:
    # No proxy, whatever the environment says: this is a loopback call to the process under test.
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=2)


def test_the_real_process_serves_health_and_the_spa_and_stops_on_sigterm(tmp_path: Path) -> None:
    port = free_port()
    config = write_config(
        tmp_path, listen={"address": f"127.0.0.1:{port}"}, public_origin=f"http://127.0.0.1:{port}"
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "zaaf_console_managed", "serve", "--config", str(config)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                with fetch(f"http://127.0.0.1:{port}/health/live") as reply:
                    assert json.load(reply) == {"status": "live"}
                    break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, "the server did not start"
                time.sleep(0.1)
        with fetch(f"http://127.0.0.1:{port}/sets/prod/") as reply:
            assert b"<title>console</title>" in reply.read()
            assert reply.headers["Content-Security-Policy"].startswith("default-src 'none'")
            assert reply.headers.get("Server") is None
    finally:
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=20)
    # uvicorn finishes a graceful shutdown and then re-raises the signal it caught, so the status is
    # "killed by SIGTERM" (-15) on a clean stop; what proves the stop was graceful is the shutdown events.
    assert process.returncode in (0, -signal.SIGTERM)
    lines = [json.loads(line) for line in stderr.strip().splitlines()]  # every line is JSON, none is plain text
    assert {"server_started", "startup_complete", "request", "shutting_down", "server_stopped"} <= {line["event"] for line in lines}
    assert all(set(line) <= LOG_FIELDS for line in lines)
    spa = next(line for line in lines if line["event"] == "request" and line["status"] == 200 and line["route"] == "/{path:path}")
    assert spa["method"] == "GET"
