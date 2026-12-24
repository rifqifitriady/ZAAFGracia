"""The real plugin server and its test helper, without a gateway."""

from __future__ import annotations

import json
import os
import stat

import grpc
import pytest

import real_plugin_server
from real_plugin_server import RealPlugin, server_environment, stubs

EXECUTE = "/gateway.plugin.v1.PluginService/Execute"
DESCRIBE = "/gateway.plugin.v1.PluginService/Describe"


@pytest.fixture
def real():
    with RealPlugin() as plugin:
        yield plugin


def call(real: RealPlugin, method: str, payload: bytes = b"", timeout: float = 5):
    with grpc.insecure_channel("unix:" + real.socket) as channel:
        return channel.unary_unary(method)(payload, timeout=timeout)


def execute_payload(real: RealPlugin, plugin: str = "chaos") -> bytes:
    pb = stubs()
    return pb.ExecuteRequest(
        sdk_version="gateway.python/v1",
        plugin_id=plugin,
        phase=pb.PHASE_BEFORE_UPSTREAM,
        route_id="api",
        method="GET",
        path="/api/x",
        plugin_config_json=json.dumps(real.binding_config).encode(),
        remaining_timeout_ms=300,
    ).SerializeToString()


def test_describe_lists_the_three_plugins(real):
    reply = call(real, DESCRIBE)
    for name in (b"add-header", b"tier", b"chaos", b"gateway.plugin/v1"):
        assert name in reply


def test_the_socket_is_private(real):
    info = os.lstat(real.socket)
    assert stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660


def test_the_control_file_steers_the_answer_and_the_events_are_reported(real):
    real.control(mode="ok", mutations=[{"op": "set", "name": "x-tier", "values": ["gold"]}])
    assert b"x-tier" in call(real, EXECUTE, execute_payload(real))
    assert real.wait_event("execute")["route_id"] == "api"
    real.control(mode="raise")
    with pytest.raises(grpc.RpcError) as error:
        call(real, EXECUTE, execute_payload(real))
    assert error.value.code() == grpc.StatusCode.INTERNAL
    assert "canary-in-exception" not in (error.value.details() or "")


def test_a_deadline_cancels_the_handler_and_the_server_survives_a_restart(real):
    real.control(mode="hang")
    with pytest.raises(grpc.RpcError):
        call(real, EXECUTE, execute_payload(real), timeout=0.2)
    real.wait_event("cancelled")
    real.restart()
    real.control(mode="ok")
    assert call(real, EXECUTE, execute_payload(real))


def test_the_server_gets_an_allow_listed_environment(monkeypatch):
    for name, value in {
        "PATH": "/usr/bin",
        "LANG": "C.UTF-8",
        "HOME": "/home/someone",
        "PYTHONPATH": "/elsewhere",
        "WATCHDOG_USEC": "1000",
        "NOTIFY_SOCKET": "/run/notify",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LC_ALL", raising=False)
    environment = server_environment({"EXTRA": "1"})
    assert environment == {
        "PATH": "/usr/bin",
        "LANG": "C.UTF-8",
        "PYTHONPATH": str(real_plugin_server.SOURCE),
        "PYTHONDONTWRITEBYTECODE": "1",
        "EXTRA": "1",
    }


def test_the_server_is_started_without_stdin_and_with_the_allow_listed_environment(monkeypatch, real):
    monkeypatch.setenv("WATCHDOG_USEC", "1000")
    monkeypatch.setenv("NOTIFY_SOCKET", "/nonexistent/notify")
    monkeypatch.setenv("PYTHONPATH", "/elsewhere")
    started = []
    popen = real_plugin_server.subprocess.Popen

    def recording_popen(*args, **kwargs):
        started.append(kwargs)
        return popen(*args, **kwargs)

    monkeypatch.setattr(real_plugin_server.subprocess, "Popen", recording_popen)
    other = RealPlugin()  # takes its environment from the one this process has now
    try:
        assert call(other, DESCRIBE)
    finally:
        other.stop()
    [kwargs] = started
    assert kwargs["stdin"] == real_plugin_server.subprocess.DEVNULL
    assert not {"WATCHDOG_USEC", "NOTIFY_SOCKET", "HOME"} & set(kwargs["env"])
    assert kwargs["env"]["PYTHONPATH"] == str(real_plugin_server.SOURCE)


def test_a_failing_spawn_closes_the_log_and_removes_the_directory(monkeypatch):
    opened = []
    real_open = open

    def tracking_open(*args, **kwargs):
        handle = real_open(*args, **kwargs)
        opened.append(handle)
        return handle

    def failing_popen(*args, **kwargs):
        raise OSError("no such interpreter")

    monkeypatch.setattr(real_plugin_server, "open", tracking_open, raising=False)
    monkeypatch.setattr(real_plugin_server.subprocess, "Popen", failing_popen)
    with pytest.raises(OSError):
        RealPlugin()
    logs = [handle for handle in opened if handle.name.endswith("server.log")]
    assert logs and all(handle.closed for handle in logs)
    assert not os.path.exists(os.path.dirname(logs[0].name))


def test_events_skips_a_line_the_plugin_is_still_writing(real):
    path = real._events
    path.write_text('{"event": "execute", "n": 1}\n{"event": "exe')
    assert [event["n"] for event in real.events()] == [1]
    with path.open("a") as handle:
        handle.write('cute", "n": 2}\n')
    assert [event["n"] for event in real.events()] == [1, 2]


def test_a_failing_setup_removes_the_directory(monkeypatch):
    made = []
    mkdtemp = real_plugin_server.tempfile.mkdtemp

    def tracking_mkdtemp(*args, **kwargs):
        made.append(mkdtemp(*args, **kwargs))
        return made[-1]

    def failing_install(*args):
        raise OSError("disk full")

    monkeypatch.setattr(real_plugin_server.tempfile, "mkdtemp", tracking_mkdtemp)
    monkeypatch.setattr(real_plugin_server, "_install_plugin", failing_install)
    with pytest.raises(OSError):
        RealPlugin()
    assert made and not os.path.exists(made[0])
