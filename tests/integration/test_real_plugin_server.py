"""The real plugin server and its test helper, without a gateway."""

from __future__ import annotations

import json
import os
import stat

import grpc
import pytest

from real_plugin_server import RealPlugin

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
    from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb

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
