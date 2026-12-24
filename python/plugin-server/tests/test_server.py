"""The servicer and the server loop with a real gRPC client over a Unix socket (C4 spec sections 8, 9, 14)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import stat
import time

import grpc
import pytest

from gateway_plugin_sdk import Continue, Mutation, Reject, Request, before_upstream
from gateway_plugin_server.config import ServerConfig
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server import server as server_module
from gateway_plugin_server.server import PROTOCOL_VERSION, serve

from helpers import execute_request, make_plugin, run, running, socket_dir


def code_of(error: grpc.aio.AioRpcError) -> grpc.StatusCode:
    return error.code()


async def expect_status(call, status: grpc.StatusCode) -> grpc.aio.AioRpcError:
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await call
    assert caught.value.code() == status, caught.value.details()
    return caught.value


def test_describe_lists_every_plugin_with_its_schema_and_hook() -> None:
    schema = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}

    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        plugins = {"b-plugin": make_plugin(handler, "b-plugin", schema), "a-plugin": make_plugin(handler, "a-plugin")}
        async with running(plugins) as server:
            info = await server.stub.Describe(pb.DescribeRequest())
        assert info.protocol_version == PROTOCOL_VERSION == "gateway.plugin/v1"
        assert info.server_version
        assert [p.name for p in info.plugins] == ["a-plugin", "b-plugin"]
        second = info.plugins[1]
        assert (second.version, second.sdk_version, list(second.hooks)) == ("1.0.0", "gateway.python/v1", [pb.PHASE_BEFORE_UPSTREAM])
        assert json.loads(second.config_schema_json) == schema

    run(scenario())


def test_execute_returns_the_mutations_in_order() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue([Mutation.set("x-tier", "gold"), Mutation.append("x-via", "a", "b"), Mutation.remove("x-old")])

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            response = await server.stub.Execute(execute_request())
        assert response.WhichOneof("action") == "continue_action"
        mutations = response.continue_action.request_header_mutations
        assert [(m.operation, m.name, list(m.values)) for m in mutations] == [
            (pb.MUTATION_OPERATION_SET, "x-tier", [b"gold"]),
            (pb.MUTATION_OPERATION_APPEND, "x-via", [b"a", b"b"]),
            (pb.MUTATION_OPERATION_REMOVE, "x-old", []),
        ]

    run(scenario())


def test_an_empty_continue_is_a_present_action() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            response = await server.stub.Execute(execute_request())
        assert response.WhichOneof("action") == "continue_action"

    run(scenario())


def test_the_handler_sees_the_request_headers_and_a_read_only_config() -> None:
    seen: list[Request] = []

    @before_upstream
    async def handler(request: Request) -> Continue:
        seen.append(request)
        return Continue()

    async def scenario() -> None:
        wire = execute_request(
            allowed_headers=[pb.Header(name="x-user", values=[b"u1", b"u2"]), pb.Header(name="x-tenant", values=[b"t"])],
            plugin_config_json=b'{"limits": {"n": 3}, "tags": ["a"]}',
        )
        async with running({"demo": make_plugin(handler)}) as server:
            await server.stub.Execute(wire)
            await server.stub.Execute(wire)
        first, second = seen
        assert (first.method, first.path, first.route_id, first.request_id) == ("GET", "/api/x", "api", "req-1")
        assert first.headers["X-User"] == ("u1", "u2") and first.headers.first("x-tenant") == "t"
        assert first.config["limits"]["n"] == 3 and first.config["tags"] == ("a",)
        assert first.config is second.config  # parsed once per distinct config
        with pytest.raises(TypeError):
            first.config["limits"]["n"] = 4  # type: ignore[index]

    run(scenario())


def test_a_reject_is_returned_with_its_headers() -> None:
    @before_upstream
    async def handler(request: Request) -> Reject:
        return Reject(429, "slow down", [("retry-after", "7"), ("content-type", "text/plain; charset=utf-8")])

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            response = await server.stub.Execute(execute_request())
        reject = response.reject_action
        assert (reject.http_status, reject.body) == (429, b"slow down")
        assert [(h.name, list(h.values)) for h in reject.headers] == [
            ("retry-after", [b"7"]),
            ("content-type", [b"text/plain; charset=utf-8"]),
        ]

    run(scenario())


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"plugin": "missing"}, grpc.StatusCode.NOT_FOUND),
        ({"sdk_version": "gateway.lua/v1"}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"phase": pb.PHASE_UNSPECIFIED}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"plugin_config_json": b"{"}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"plugin_config_json": b"[1]"}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"allowed_headers": [pb.Header(name="x-a", values=["é".encode()])]}, grpc.StatusCode.INVALID_ARGUMENT),
    ],
)
def test_a_request_the_server_cannot_serve_gets_a_status_the_gateway_does_not_count(fields: dict, status: grpc.StatusCode) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            await expect_status(server.stub.Execute(execute_request(**fields)), status)

    run(scenario())


def test_a_handler_error_is_internal_with_a_fixed_message_and_its_class_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        raise RuntimeError("detail-sentinel")

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            error = await expect_status(server.stub.Execute(execute_request()), grpc.StatusCode.INTERNAL)
            assert "detail-sentinel" not in (error.details() or "")

    with caplog.at_level(logging.ERROR):
        run(scenario())
    assert "handler_error plugin=demo error=RuntimeError" in caplog.text


@pytest.mark.parametrize("answer", [None, {"a": 1}, "continue"])
def test_a_handler_that_returns_something_else_is_internal(answer: object) -> None:
    async def handler(request: Request) -> object:
        return answer

    handler.__gateway_hook__ = "before_upstream"  # type: ignore[attr-defined]

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:  # type: ignore[arg-type]
            await expect_status(server.stub.Execute(execute_request()), grpc.StatusCode.INTERNAL)

    run(scenario())


def test_a_slow_handler_is_stopped_at_the_request_budget() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        await asyncio.sleep(5)
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            started = time.monotonic()
            await expect_status(server.stub.Execute(execute_request(remaining_timeout_ms=50)), grpc.StatusCode.DEADLINE_EXCEEDED)
            assert time.monotonic() - started < 1.0

    run(scenario())


def test_a_timeout_inside_the_handler_is_a_plugin_error_not_a_deadline() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        await asyncio.wait_for(asyncio.sleep(1), 0.01)
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            await expect_status(server.stub.Execute(execute_request(remaining_timeout_ms=900)), grpc.StatusCode.INTERNAL)

    run(scenario())


def test_a_client_cancel_reaches_the_handler() -> None:
    async def scenario() -> None:
        started, cancelled = asyncio.Event(), asyncio.Event()

        @before_upstream
        async def handler(request: Request) -> Continue:
            started.set()
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return Continue()

        async with running({"demo": make_plugin(handler)}) as server:
            call = server.stub.Execute(execute_request(remaining_timeout_ms=1000))
            await asyncio.wait_for(started.wait(), 5)
            call.cancel()
            await asyncio.wait_for(cancelled.wait(), 5)

    run(scenario())


def test_calls_beyond_max_in_flight_are_answered_resource_exhausted() -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        @before_upstream
        async def handler(request: Request) -> Continue:
            started.set()
            await asyncio.sleep(0.3)
            return Continue()

        async with running({"demo": make_plugin(handler)}, max_in_flight=1) as server:
            first = asyncio.ensure_future(server.stub.Execute(execute_request()))
            await asyncio.wait_for(started.wait(), 5)
            await expect_status(server.stub.Execute(execute_request()), grpc.StatusCode.RESOURCE_EXHAUSTED)
            assert (await first).WhichOneof("action") == "continue_action"

    run(scenario())


def test_a_request_over_max_request_bytes_is_refused_by_the_transport() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}, max_request_bytes=1024) as server:
            await expect_status(server.stub.Execute(execute_request(plugin_config_json=b'{"a": "' + b"x" * 2048 + b'"}')), grpc.StatusCode.RESOURCE_EXHAUSTED)

    run(scenario())


def test_an_answer_over_max_response_bytes_is_out_of_range_which_the_gateway_does_not_count() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue([Mutation.set("x-big", "a" * 300)])

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}, max_response_bytes=256) as server:
            await expect_status(server.stub.Execute(execute_request()), grpc.StatusCode.OUT_OF_RANGE)

    run(scenario())


def test_a_describe_answer_the_gateway_would_refuse_stops_the_start(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    plugin = make_plugin(handler, schema={"type": "object", "description": "d" * 400})
    monkeypatch.setattr(server_module, "MAX_DESCRIBE_BYTES", 256)

    async def scenario() -> None:
        config = ServerConfig(str(tmp_path / "p.sock"), "/unused")
        with pytest.raises(ValueError, match="Describe answer"):
            await serve(config, {"demo": plugin}, asyncio.Event())

    run(scenario())


def test_the_socket_is_private_and_removed_on_stop() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            info = os.lstat(server.socket)
            assert stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660 and info.st_uid == os.geteuid()
            path = server.socket
        assert not os.path.exists(path)

    run(scenario())


@pytest.mark.parametrize(
    "config",
    [
        b'{"a":' * 4000 + b"1" + b"}" * 4000,  # nested far deeper than the gateway ever sends
        b'{"a": NaN}',
        b'{"a": 1, "a": 2}',
        b"\xef\xbb\xbf{}",
        b"\xff",
    ],
)
def test_a_config_that_is_not_one_clean_json_object_is_invalid_argument(config: bytes) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            await expect_status(server.stub.Execute(execute_request(plugin_config_json=config)), grpc.StatusCode.INVALID_ARGUMENT)

    run(scenario())


def test_a_config_nested_as_deep_as_the_gateway_allows_is_served() -> None:
    seen: list[Request] = []

    @before_upstream
    async def handler(request: Request) -> Continue:
        seen.append(request)
        return Continue()

    deep = b'{"a":' * 126 + b"1" + b"}" * 126

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            await server.stub.Execute(execute_request(plugin_config_json=deep))
        node = seen[0].config
        for _ in range(126):
            node = node["a"]
        assert node == 1

    run(scenario())


def test_a_failure_after_the_bind_still_stops_the_server_and_removes_the_socket() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    def refuse() -> None:
        raise RuntimeError("not ready")

    async def scenario() -> None:
        directory = socket_dir()
        try:
            config = ServerConfig(os.path.join(directory, "p.sock"), "/unused")
            with pytest.raises(RuntimeError, match="not ready"):
                await serve(config, {"demo": make_plugin(handler)}, asyncio.Event(), refuse)
            assert not os.path.exists(config.socket_path)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    run(scenario())


def test_the_server_serves_again_on_the_same_path_after_a_stop() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        directory = socket_dir()
        try:
            config = ServerConfig(os.path.join(directory, "p.sock"), "/unused")
            for _ in range(2):
                stop, ready = asyncio.Event(), asyncio.Event()
                task = asyncio.create_task(serve(config, {"demo": make_plugin(handler)}, stop, ready.set))
                await asyncio.wait_for(ready.wait(), 10)
                stop.set()
                await asyncio.wait_for(task, 10)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    run(scenario())


def test_a_handler_that_swallows_the_budget_cancel_still_gets_a_deadline_not_a_late_answer() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            pass  # a plugin bug: the SDK tells authors never to do this
        return Continue([Mutation.set("x-late", "yes")])

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            await expect_status(server.stub.Execute(execute_request(remaining_timeout_ms=50)), grpc.StatusCode.DEADLINE_EXCEEDED)

    run(scenario())


def test_the_server_log_never_holds_a_header_value_or_a_config_value(caplog: pytest.LogCaptureFixture) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        raise RuntimeError("plugin failed")

    async def scenario() -> None:
        wire = execute_request(
            allowed_headers=[pb.Header(name="x-user", values=[b"header-sentinel"])],
            plugin_config_json=b'{"key": "config-sentinel"}',
        )
        async with running({"demo": make_plugin(handler)}) as server:
            await expect_status(server.stub.Execute(wire), grpc.StatusCode.INTERNAL)
            await expect_status(server.stub.Execute(execute_request(plugin_config_json=b"{")), grpc.StatusCode.INVALID_ARGUMENT)

    with caplog.at_level(logging.DEBUG):
        run(scenario())
    assert "handler_error plugin=demo" in caplog.text
    assert "header-sentinel" not in caplog.text and "config-sentinel" not in caplog.text


def test_the_log_holds_no_exception_message_from_plugin_code_even_in_a_chain(caplog: pytest.LogCaptureFixture) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        user = request.headers.first("x-user")
        try:
            raise KeyError(request.config["key"])
        except KeyError as inner:
            raise ValueError(f"invalid user {user}") from inner

    async def scenario() -> None:
        wire = execute_request(
            allowed_headers=[pb.Header(name="x-user", values=[b"header-sentinel"])],
            plugin_config_json=b'{"key": "config-sentinel"}',
        )
        async with running({"demo": make_plugin(handler)}) as server:
            await expect_status(server.stub.Execute(wire), grpc.StatusCode.INTERNAL)

    with caplog.at_level(logging.DEBUG):
        run(scenario())
    assert "handler_error plugin=demo error=ValueError" in caplog.text
    assert "KeyError" in caplog.text and "in handler" in caplog.text  # the chain and the frames are there
    assert "header-sentinel" not in caplog.text and "config-sentinel" not in caplog.text
    assert all(record.exc_info is None and record.exc_text is None for record in caplog.records)


def test_a_cancel_the_handler_raised_itself_is_a_plugin_error_answered_at_once() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        raise asyncio.CancelledError

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            started = time.monotonic()
            await expect_status(server.stub.Execute(execute_request(remaining_timeout_ms=900), timeout=2), grpc.StatusCode.INTERNAL)
            assert time.monotonic() - started < 0.5

    run(scenario())
