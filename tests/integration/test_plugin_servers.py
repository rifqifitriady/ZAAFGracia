"""The fake plugin server speaks the contract the Rust client expects."""

import grpc
import pytest

from plugin_servers import FakePlugin

EXECUTE = "/gateway.plugin.v1.PluginService/Execute"
DESCRIBE = "/gateway.plugin.v1.PluginService/Describe"


@pytest.fixture
def fake():
    with FakePlugin() as f:
        yield f


def call(fake, method, payload=b"", timeout=5):
    with grpc.insecure_channel("unix:" + fake.socket) as channel:
        return channel.unary_unary(method)(payload, timeout=timeout)


def test_describe_lists_the_protocol_and_the_plugin(fake):
    reply = call(fake, DESCRIBE)
    assert b"gateway.plugin/v1" in reply and b"enrich" in reply and b"gateway.python/v1" in reply


def test_execute_continues_with_the_configured_mutations(fake):
    assert call(fake, EXECUTE) == b"\x0a\x00"
    fake.command('mutate [{"op": "set", "name": "x-tier", "values": ["gold"]}]')
    reply = call(fake, EXECUTE)
    assert b"x-tier" in reply and b"gold" in reply
    event = fake.wait_event("execute")
    assert event["remaining_timeout_ms"] == 0 and event["time_remaining_ms"] > 0


def test_modes_change_the_answer(fake):
    fake.command("mode empty")
    assert call(fake, EXECUTE) == b""
    fake.command("mode exhausted")
    with pytest.raises(grpc.RpcError) as error:
        call(fake, EXECUTE)
    assert error.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
    fake.command("mode status INTERNAL")
    with pytest.raises(grpc.RpcError) as error:
        call(fake, EXECUTE)
    assert error.value.code() == grpc.StatusCode.INTERNAL


def test_a_cancelled_call_is_reported(fake):
    fake.command("mode hang")
    with pytest.raises(grpc.RpcError):
        call(fake, EXECUTE, timeout=0.2)
    fake.wait_event("cancelled")


def test_the_socket_is_not_world_accessible(fake):
    import os
    import stat

    assert stat.S_IMODE(os.lstat(fake.socket).st_mode) & 0o007 == 0
