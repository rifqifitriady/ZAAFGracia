#!/bin/sh
# Regenerates src/gateway_distributor/proto/gateway/control/v1/control_pb2{,_grpc}.py from
# contracts/proto/gateway/control/v1/control.proto. This is the only copy of the generated code in
# the repository: the control plane and the Kubernetes controller import it from here. The import
# path maps the proto directory onto the package, so the generated modules import each other as
# gateway_distributor.proto.gateway.control.v1. Needs grpcio-tools (the `codegen` extra of this
# package or of the control plane).
# Usage: scripts/gen_proto.sh [PYTHON]   (default: the control plane's .venv)
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
python=${1:-"$here/../control-plane/.venv/bin/python"}
# A relative interpreter path (`.venv/bin/python`) means relative to where the caller stands.
case $python in
  /*) ;;
  */*) python=$(pwd)/$python ;;
esac
cd "$here"
"$python" -m grpc_tools.protoc \
  -Igateway_distributor/proto=../../contracts/proto \
  --python_out=src \
  --grpc_python_out=src \
  gateway_distributor/proto/gateway/control/v1/control.proto
