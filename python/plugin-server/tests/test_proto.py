"""The generated wire contract (C4a spec section 8): the additive changes are present, nothing
existing moved, and a message survives a round trip."""

from __future__ import annotations

import grpc

from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc


def numbers(message: type) -> dict[str, int]:
    return {field.name: field.number for field in message.DESCRIPTOR.fields}


def test_the_mutation_operations_keep_their_numbers_and_gain_append() -> None:
    assert {value.name: value.number for value in pb.MutationOperation.DESCRIPTOR.values} == {
        "MUTATION_OPERATION_UNSPECIFIED": 0,
        "MUTATION_OPERATION_SET": 1,
        "MUTATION_OPERATION_REMOVE": 2,
        "MUTATION_OPERATION_APPEND": 3,
    }
    assert pb.MUTATION_OPERATION_APPEND == 3


def test_the_service_has_execute_and_describe() -> None:
    service = pb.DESCRIPTOR.services_by_name["PluginService"]
    assert [(m.name, m.input_type.name, m.output_type.name) for m in service.methods] == [
        ("Execute", "ExecuteRequest", "ExecuteResponse"),
        ("Describe", "DescribeRequest", "DescribeResponse"),
    ]
    # The stub a client builds (a channel connects lazily, so nothing is dialled here) and the
    # servicer base class the C4c server subclasses.
    with grpc.insecure_channel("unix:/nonexistent/plugin.sock") as channel:
        stub = rpc.PluginServiceStub(channel)
        assert callable(stub.Execute)
        assert callable(stub.Describe)
    for name in ("Execute", "Describe"):
        assert callable(getattr(rpc.PluginServiceServicer, name))


def test_execute_request_fields_are_unchanged() -> None:
    assert numbers(pb.ExecuteRequest) == {
        "sdk_version": 1,
        "request_id": 2,
        "route_id": 3,
        "plugin_id": 4,
        "phase": 5,
        "method": 6,
        "path": 7,
        "allowed_headers": 8,
        "plugin_config_json": 9,
        "remaining_timeout_ms": 10,
    }


def test_the_describe_messages_have_the_documented_fields() -> None:
    assert numbers(pb.DescribeRequest) == {}
    assert numbers(pb.PluginInfo) == {
        "name": 1,
        "version": 2,
        "sdk_version": 3,
        "config_schema_json": 4,
        "hooks": 5,
    }
    assert numbers(pb.DescribeResponse) == {"protocol_version": 1, "server_version": 2, "plugins": 3}


def test_a_describe_response_round_trips() -> None:
    response = pb.DescribeResponse(
        protocol_version="gateway.plugin/v1",
        server_version="0.2.0",
        plugins=[
            pb.PluginInfo(
                name="tier",
                version="1.0.0",
                sdk_version="gateway.python/v1",
                config_schema_json=b'{"type":"object"}',
                hooks=[pb.PHASE_BEFORE_UPSTREAM],
            )
        ],
    )
    again = pb.DescribeResponse.FromString(response.SerializeToString())
    assert again == response
    assert again.plugins[0].hooks == [pb.PHASE_BEFORE_UPSTREAM]


def test_an_append_mutation_round_trips() -> None:
    action = pb.ContinueAction(
        request_header_mutations=[
            pb.HeaderMutation(operation=pb.MUTATION_OPERATION_APPEND, name="x-tier", values=[b"gold"])
        ]
    )
    again = pb.ExecuteResponse.FromString(pb.ExecuteResponse(continue_action=action).SerializeToString())
    assert again.WhichOneof("action") == "continue_action"
    assert again.continue_action.request_header_mutations[0].operation == pb.MUTATION_OPERATION_APPEND
