"""The gRPC servicer and the server loop (C4 spec sections 8, 9.2 and 14)."""

from __future__ import annotations

import json
from importlib import metadata
from types import MappingProxyType
from typing import Any

from gateway_plugin_sdk import SDK_VERSION, Continue, Mutation, Reject

from .limits import MAX_DESCRIBE_BYTES
from .loader import LoadedPlugin
from .proto.gateway.plugin.v1 import plugin_pb2 as pb

PROTOCOL_VERSION = "gateway.plugin/v1"
DRAIN_SECONDS = 2.0
_OPERATIONS = {
    "set": pb.MUTATION_OPERATION_SET,
    "append": pb.MUTATION_OPERATION_APPEND,
    "remove": pb.MUTATION_OPERATION_REMOVE,
}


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
