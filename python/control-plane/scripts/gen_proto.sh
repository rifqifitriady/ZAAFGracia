#!/bin/sh
# Regenerates src/gateway_control/proto/gateway/control/v1/control_pb2{,_grpc}.py from
# contracts/proto/gateway/control/v1/control.proto (C2). The import path maps the proto
# directory onto the package, so the generated modules import each other as
# gateway_control.proto.gateway.control.v1. Needs grpcio-tools (the `codegen` extra).
# Usage: scripts/gen_proto.sh [PYTHON]   (default: the package's .venv)
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
python=${1:-"$here/.venv/bin/python"}
cd "$here"
"$python" -m grpc_tools.protoc \
  -Igateway_control/proto=../../contracts/proto \
  --python_out=src \
  --grpc_python_out=src \
  gateway_control/proto/gateway/control/v1/control.proto
