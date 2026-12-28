"""The generated code of `control.proto`: one copy in the repository, current, and the same wire
schema the control plane shipped before the extraction."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from google.protobuf import descriptor_pb2

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.proto.gateway.control.v1 import control_pb2_grpc as rpc

REPO = Path(__file__).resolve().parents[3]

# The SHA-256 of the descriptor as the control plane generated it, when the file was still named
# `gateway_control/proto/gateway/control/v1/control.proto`. The file name is part of the serialized
# descriptor and changed with the package; nothing on the wire carries it. A field, number, name or
# type change fails here until this constant is updated on purpose, together with `DESCRIPTOR_SHA256`
# in `python/control-plane/tests/test_proto.py` (the two tests fail for the same changes).
WIRE_SHA256 = "a4891b617d1935138cbef6fad2a5239e750e5a9749ee11d3e6c2e2490912a5e8"
FORMER_FILE_NAME = "gateway_control/proto/gateway/control/v1/control.proto"


def test_the_wire_schema_is_the_one_the_control_plane_shipped() -> None:
    descriptor = descriptor_pb2.FileDescriptorProto()
    pb.DESCRIPTOR.CopyToProto(descriptor)
    assert descriptor.name == "gateway_distributor/proto/gateway/control/v1/control.proto"
    descriptor.name = FORMER_FILE_NAME
    assert hashlib.sha256(descriptor.SerializeToString()).hexdigest() == WIRE_SHA256


def test_the_generated_service_is_importable_from_inside_the_package() -> None:
    assert hasattr(rpc, "ConfigurationServiceServicer") and hasattr(rpc, "add_ConfigurationServiceServicer_to_server")


SKIPPED_DIRECTORIES = {".git", ".worktrees", "target", "node_modules", "__pycache__", "build", "dist", "venv"}
GENERATED_NAMES = {"control_pb2.py", "control_pb2_grpc.py"}


def generated_copies() -> list[str]:
    found = []
    for directory, subdirectories, files in os.walk(REPO):
        subdirectories[:] = [
            d for d in subdirectories if d not in SKIPPED_DIRECTORIES and not d.startswith(".venv") and not d.endswith(".egg-info")
        ]
        found += [Path(directory, name).relative_to(REPO).as_posix() for name in files if name in GENERATED_NAMES]
    return sorted(found)


def test_there_is_one_copy_of_the_generated_code() -> None:
    folder = "python/distributor-core/src/gateway_distributor/proto/gateway/control/v1"
    assert generated_copies() == [f"{folder}/control_pb2.py", f"{folder}/control_pb2_grpc.py"]
