"""The gRPC servicer and the server loop (C4 spec sections 8, 9.2 and 14)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from importlib import metadata
from types import MappingProxyType
from typing import Any

import grpc

from gateway_plugin_sdk import SDK_VERSION, Continue, Headers, Mutation, Reject, Request

from . import uds
from .config import ServerConfig
from .limits import MAX_DESCRIBE_BYTES, call_budget, new_server
from .loader import LoadedPlugin
from .proto.gateway.plugin.v1 import plugin_pb2 as pb
from .proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc
from .strict_json import fits_gateway_parser, loads_strict

log = logging.getLogger("gateway_plugin_server.server")

PROTOCOL_VERSION = "gateway.plugin/v1"
DRAIN_SECONDS = 2.0
_OPERATIONS = {
    "set": pb.MUTATION_OPERATION_SET,
    "append": pb.MUTATION_OPERATION_APPEND,
    "remove": pb.MUTATION_OPERATION_REMOVE,
}
_CONFIG_CACHE_LIMIT = 128


def server_version() -> str:
    try:
        return metadata.version("gateway-plugin-server")
    except metadata.PackageNotFoundError:
        return "unknown"


def freeze(value: Any) -> Any:
    """A JSON value made read-only: objects become mappings, arrays become tuples."""
    if isinstance(value, dict):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(freeze(item) for item in value)
    return value


def describe_response(plugins: dict[str, LoadedPlugin]) -> pb.DescribeResponse:
    """What `Describe` answers: the protocol, the server version and every loaded plugin."""
    return pb.DescribeResponse(
        protocol_version=PROTOCOL_VERSION,
        server_version=server_version(),
        plugins=[
            pb.PluginInfo(
                name=name,
                version=plugin.manifest.version,
                sdk_version=SDK_VERSION,
                config_schema_json=json.dumps(plugin.manifest.config_schema, separators=(",", ":"), sort_keys=True).encode(),
                hooks=[pb.PHASE_BEFORE_UPSTREAM],
            )
            for name, plugin in sorted(plugins.items())
        ],
    )


def check_describe_fits(plugins: dict[str, LoadedPlugin]) -> None:
    """The gateway refuses a `Describe` answer over 1 MiB, which would make every handshake
    fail; better to stop at start-up than to be unreachable."""
    size = describe_response(plugins).ByteSize()
    if size > MAX_DESCRIBE_BYTES:
        raise ValueError(f"the Describe answer is {size} bytes, over the {MAX_DESCRIBE_BYTES} the gateway accepts; shrink config_schema")


def encode_answer(answer: object) -> pb.ExecuteResponse:
    """The SDK answer as the wire message; anything else is a plugin bug."""
    if isinstance(answer, Continue):
        return pb.ExecuteResponse(
            continue_action=pb.ContinueAction(
                request_header_mutations=[_mutation(m) for m in answer.mutations],
            )
        )
    if isinstance(answer, Reject):
        return pb.ExecuteResponse(
            reject_action=pb.RejectAction(
                http_status=answer.status,
                body=answer.body,
                headers=[pb.Header(name=name, values=[value.encode()]) for name, value in answer.headers],
            )
        )
    raise TypeError(f"a handler returns Continue or Reject, not {type(answer).__name__}")


def _mutation(mutation: Mutation) -> pb.HeaderMutation:
    return pb.HeaderMutation(
        operation=_OPERATIONS[mutation.op],
        name=mutation.name,
        values=[value.encode() for value in mutation.values],
    )


class PluginServicer(rpc.PluginServiceServicer):
    def __init__(self, plugins: dict[str, LoadedPlugin], config: ServerConfig) -> None:
        self._plugins = plugins
        self._config = config
        self._configs: dict[tuple[str, bytes], Any] = {}

    async def Describe(self, request: pb.DescribeRequest, context: grpc.aio.ServicerContext) -> pb.DescribeResponse:
        return describe_response(self._plugins)

    async def Execute(self, request: pb.ExecuteRequest, context: grpc.aio.ServicerContext) -> pb.ExecuteResponse:
        if request.sdk_version != SDK_VERSION or request.phase != pb.PHASE_BEFORE_UPSTREAM:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "unsupported sdk_version or phase")
        plugin = self._plugins.get(request.plugin_id)
        if plugin is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, "unknown plugin")
        try:
            sdk_request = self._request(request)
        except ValueError:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "malformed request")

        timeout = asyncio.timeout(call_budget(request.remaining_timeout_ms, context.time_remaining()))
        failure: tuple[grpc.StatusCode, str] | None = None
        answer: object = None
        try:
            async with timeout:
                answer = await plugin.handler(sdk_request)
        except asyncio.CancelledError:
            log.debug("call_cancelled plugin=%s", request.plugin_id)
            raise
        except Exception as error:
            if isinstance(error, TimeoutError) and timeout.expired():
                log.warning("handler_deadline plugin=%s", request.plugin_id)
                failure = (grpc.StatusCode.DEADLINE_EXCEEDED, "deadline exceeded")
            else:
                log.error("handler_error plugin=%s error=%s", request.plugin_id, type(error).__name__, exc_info=error)
                failure = (grpc.StatusCode.INTERNAL, "plugin failed")
        else:
            if timeout.expired():  # the handler swallowed the cancel: its answer came too late to use
                log.warning("handler_deadline plugin=%s", request.plugin_id)
                failure = (grpc.StatusCode.DEADLINE_EXCEEDED, "deadline exceeded")
        if failure is not None:
            await context.abort(*failure)

        try:
            response = encode_answer(answer)
        except (TypeError, ValueError) as error:
            log.error("bad_answer plugin=%s error=%s", request.plugin_id, type(error).__name__)
            await context.abort(grpc.StatusCode.INTERNAL, "plugin failed")
        if response.ByteSize() > self._config.max_response_bytes:
            log.error("answer_too_large plugin=%s", request.plugin_id)
            await context.abort(grpc.StatusCode.INTERNAL, "answer too large")
        return response

    def _request(self, wire: pb.ExecuteRequest) -> Request:
        headers = Headers((h.name, [v.decode("ascii") for v in h.values]) for h in wire.allowed_headers)
        return Request(
            method=wire.method,
            path=wire.path,
            route_id=wire.route_id,
            request_id=wire.request_id,
            headers=headers,
            config=self._parse_config(wire.plugin_id, wire.plugin_config_json),
        )

    def _parse_config(self, plugin: str, raw: bytes) -> Any:
        key = (plugin, raw)
        cached = self._configs.get(key)
        if cached is not None:
            return cached
        value = loads_strict(raw) if raw else {}
        if not isinstance(value, dict):
            raise ValueError("the plugin config is not an object")
        if not fits_gateway_parser(value):
            raise ValueError("the plugin config nests deeper than the gateway ever sends")
        frozen = freeze(value)
        if len(self._configs) >= _CONFIG_CACHE_LIMIT:
            self._configs.clear()
        self._configs[key] = frozen
        return frozen


async def serve(
    config: ServerConfig,
    plugins: dict[str, LoadedPlugin],
    stop: asyncio.Event,
    on_ready: Callable[[], None] = lambda: None,
) -> None:
    """Runs the server until `stop` is set, then drains for at most `DRAIN_SECONDS`."""
    check_describe_fits(plugins)
    uds.prepare_socket_path(config.socket_path)
    server = new_server(config)
    rpc.add_PluginServiceServicer_to_server(PluginServicer(plugins, config), server)
    uds.bind(server, config.socket_path)
    try:
        await server.start()
        log.info("listening plugins=%d", len(plugins))
        on_ready()
        await stop.wait()
    finally:
        await server.stop(DRAIN_SECONDS)
        uds.remove_socket(config.socket_path)
        log.info("stopped")
