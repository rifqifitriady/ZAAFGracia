"""The checked-in Python code generated from contracts/proto (C2 spec §5.5; since K1a it lives in the
distributor core, `gateway_distributor.proto`): it imports from inside the package and round-trips the
messages the distributor sends."""

from __future__ import annotations

import hashlib

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.proto.gateway.control.v1 import control_pb2_grpc as rpc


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


# The SHA-256 of the serialized descriptor, which excludes comments (C3 §8). A field,
# number, name or type change fails here until this constant is updated on purpose. The file name is
# part of the serialized descriptor, so K1a's move of the generated code from `gateway_control.proto`
# to `gateway_distributor.proto` changed this value and nothing on the wire: the core's
# `tests/test_proto.py` proves the schema equal to the former value (`a4891b61...`). Update this
# constant together with `WIRE_SHA256` in `python/distributor-core/tests/test_proto.py`.
DESCRIPTOR_SHA256 = "250adf40dd678bf3f1b0fa3bcb84003d76c902308183f6c81b04880780ed80bc"


def test_the_descriptor_is_pinned() -> None:
    assert hashlib.sha256(pb.DESCRIPTOR.serialized_pb).hexdigest() == DESCRIPTOR_SHA256


def test_the_staleness_limit_is_field_7() -> None:
    field = pb.Snapshot.DESCRIPTOR.fields_by_name["max_stale_seconds"]
    assert (field.number, field.type) == (7, field.TYPE_UINT64)


def test_the_secret_bundle_digest_is_field_9() -> None:
    field = pb.Snapshot.DESCRIPTOR.fields_by_name["secrets_sha256"]
    assert (field.number, field.type) == (9, field.TYPE_BYTES)


def test_the_certificate_fields_use_the_next_free_numbers() -> None:
    entry = pb.CredentialEntry.DESCRIPTOR.fields_by_name
    assert (entry["match_kind"].number, entry["match_value"].number) == (7, 8)
    assert entry["match_value"].type == entry["match_value"].TYPE_BYTES
    revoked = pb.CredentialRevoked.DESCRIPTOR.fields_by_name
    assert (revoked["revoked_kind"].number, revoked["revoked_value"].number) == (3, 4)
    assert pb.CertMatchKind.Value("CERT_MATCH_SPKI_SHA256") == 3
    assert pb.CertRevokedKind.Value("CERT_REVOKED_SPKI_SHA256") == 2
    # The fields the API key work shipped keep their numbers.
    assert (entry["lookup_id"].number, entry["consumer_id"].number) == (1, 6)
    assert pb.CredentialKind.Value("CREDENTIAL_KIND_CLIENT_CERT") == 2
