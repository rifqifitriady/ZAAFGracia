"""The pure parts of the server: read-only values, the Describe answer and the wire form of an answer."""

from __future__ import annotations

import json
from types import MappingProxyType

import pytest

from gateway_plugin_sdk import Continue, Mutation, Reject, Request, before_upstream
from gateway_plugin_server import server as server_module
from gateway_plugin_server.loader import LoadedPlugin
from gateway_plugin_server.manifest import Manifest
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.server import (
    PROTOCOL_VERSION,
    check_describe_fits,
    describe_failure,
    describe_response,
    encode_answer,
    freeze,
    server_version,
)


@before_upstream
async def _handler(request: Request) -> Continue:
    return Continue()


def _plugin(name: str, schema: dict | None = None) -> LoadedPlugin:
    return LoadedPlugin(Manifest(name, "1.0.0", schema if schema is not None else {"type": "object"}), _handler)


def test_freeze_makes_objects_mappings_and_arrays_tuples() -> None:
    frozen = freeze({"a": [1, {"b": [2, 3]}], "c": "text", "d": None})
    assert isinstance(frozen, MappingProxyType)
    assert frozen["a"][0] == 1 and frozen["a"][1]["b"] == (2, 3)
    assert frozen["c"] == "text" and frozen["d"] is None
    with pytest.raises(TypeError):
        frozen["x"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        frozen["a"][1]["b"][0] = 9  # type: ignore[index]


def test_the_server_version_is_a_non_empty_string() -> None:
    assert isinstance(server_version(), str) and server_version()


def test_describe_sorts_by_name_and_writes_compact_sorted_schemas() -> None:
    plugins = {"b": _plugin("b", {"type": "object", "properties": {"z": {"type": "string"}, "a": {"type": "string"}}}), "a": _plugin("a")}
    response = describe_response(plugins)
    assert response.protocol_version == PROTOCOL_VERSION == "gateway.plugin/v1"
    assert [p.name for p in response.plugins] == ["a", "b"]
    assert response.plugins[1].config_schema_json == b'{"properties":{"a":{"type":"string"},"z":{"type":"string"}},"type":"object"}'
    assert list(response.plugins[0].hooks) == [pb.PHASE_BEFORE_UPSTREAM]
    assert response.plugins[0].sdk_version == "gateway.python/v1"


def test_a_describe_answer_over_the_gateway_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    plugins = {"a": _plugin("a", {"type": "object", "description": "d" * 400})}
    check_describe_fits(plugins)
    monkeypatch.setattr(server_module, "MAX_DESCRIBE_BYTES", 256)
    with pytest.raises(ValueError, match="Describe answer"):
        check_describe_fits(plugins)


def test_a_continue_becomes_ordered_mutations_with_byte_values() -> None:
    response = encode_answer(Continue([Mutation.set("x-a", "1"), Mutation.append("x-b", "p", "q"), Mutation.remove("x-c")]))
    assert response.WhichOneof("action") == "continue_action"
    assert [(m.operation, m.name, list(m.values)) for m in response.continue_action.request_header_mutations] == [
        (pb.MUTATION_OPERATION_SET, "x-a", [b"1"]),
        (pb.MUTATION_OPERATION_APPEND, "x-b", [b"p", b"q"]),
        (pb.MUTATION_OPERATION_REMOVE, "x-c", []),
    ]


def test_an_empty_continue_still_selects_the_action() -> None:
    assert encode_answer(Continue()).WhichOneof("action") == "continue_action"


def test_a_reject_becomes_a_reject_action() -> None:
    response = encode_answer(Reject(429, "slow", [("retry-after", "3")]))
    assert response.WhichOneof("action") == "reject_action"
    assert (response.reject_action.http_status, response.reject_action.body) == (429, b"slow")
    assert [(h.name, list(h.values)) for h in response.reject_action.headers] == [("retry-after", [b"3"])]


@pytest.mark.parametrize("answer", [None, {"a": 1}, "continue", 7, [Mutation.remove("x")]])
def test_anything_but_continue_or_reject_is_a_type_error(answer: object) -> None:
    with pytest.raises(TypeError):
        encode_answer(answer)


def test_the_describe_answer_is_valid_json_per_plugin() -> None:
    response = describe_response({"a": _plugin("a", {"type": "object", "maxProperties": 3})})
    assert json.loads(response.plugins[0].config_schema_json) == {"type": "object", "maxProperties": 3}


def _recurse(depth: int) -> None:
    if depth:
        _recurse(depth - 1)
    raise ValueError("message-sentinel")


def test_a_failure_is_described_by_class_and_frames_without_the_message() -> None:
    try:
        try:
            raise KeyError("cause-sentinel")
        except KeyError as inner:
            raise ValueError("message-sentinel") from inner
    except ValueError as error:
        text = describe_failure(error)
    assert text.startswith("ValueError")
    assert "KeyError" in text and "test_a_failure_is_described_by_class_and_frames_without_the_message" in text
    assert "sentinel" not in text


def test_the_frames_of_a_failure_are_capped_to_the_innermost_ones() -> None:
    try:
        _recurse(60)
    except ValueError as error:
        text = describe_failure(error)
    assert text.count("in _recurse") == 20
    assert "sentinel" not in text


def test_a_cyclic_exception_chain_is_described_once_per_exception() -> None:
    first, second = ValueError("a"), KeyError("b")
    first.__context__, second.__context__ = second, first
    text = describe_failure(first)
    assert text.count("ValueError") == 1 and text.count("KeyError") == 1
