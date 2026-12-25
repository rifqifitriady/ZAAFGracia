"""The checked-in Python code generated from contracts/proto (C2 spec §5.5): it imports from inside
the package and round-trips the messages the distributor sends."""

from __future__ import annotations

import hashlib

from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.proto.gateway.control.v1 import control_pb2_grpc as rpc


def test_the_generated_code_round_trips_a_snapshot() -> None:
    message = pb.ControlMessage(
        snapshot=pb.Snapshot(
            deployment_set_id="s",
            revision=pb.Revision(source_id="control-plane:s", epoch="1", generation=2, snapshot_id="s/1/2", payload_sha256=b"x" * 32),
            payload_format="gateway.example.org/v1alpha1+json",
            runtime_config_json=b"{}",
            required_capabilities=["routing", "managed"],
        )
    )
    parsed = pb.ControlMessage.FromString(message.SerializeToString())
    assert parsed.WhichOneof("payload") == "snapshot"
    assert parsed.snapshot.revision.generation == 2
    assert pb.ApplyStatus.Name(pb.APPLY_STATUS_NACK) == "APPLY_STATUS_NACK"
    assert hasattr(rpc, "ConfigurationServiceServicer") and hasattr(rpc, "add_ConfigurationServiceServicer_to_server")


# The SHA-256 of the serialized descriptor, which excludes comments (C3 §8, C2 review A14). A field,
# number, name or type change fails here until this constant is updated on purpose.
DESCRIPTOR_SHA256 = "a4891b617d1935138cbef6fad2a5239e750e5a9749ee11d3e6c2e2490912a5e8"


def test_the_descriptor_is_pinned() -> None:
    assert hashlib.sha256(pb.DESCRIPTOR.serialized_pb).hexdigest() == DESCRIPTOR_SHA256


def test_the_staleness_limit_is_field_7() -> None:
    field = pb.Snapshot.DESCRIPTOR.fields_by_name["max_stale_seconds"]
    assert (field.number, field.type) == (7, field.TYPE_UINT64)


def test_the_secret_bundle_digest_is_field_9() -> None:
    field = pb.Snapshot.DESCRIPTOR.fields_by_name["secrets_sha256"]
    assert (field.number, field.type) == (9, field.TYPE_BYTES)
