#!/bin/sh
# Regenerates src/gateway_plugin_server/proto/gateway/plugin/v1/plugin_pb2{,_grpc}.py from
# contracts/proto/gateway/plugin/v1/plugin.proto (C4). The import path maps the proto
# directory onto the package, so the generated modules import each other as
# gateway_plugin_server.proto.gateway.plugin.v1. Needs grpcio-tools (the `codegen` extra).
# Usage: scripts/gen_proto.sh [PYTHON]   (default: the package's .venv)
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
python=${1:-"$here/.venv/bin/python"}
cd "$here"
"$python" -m grpc_tools.protoc \
  -Igateway_plugin_server/proto=../../contracts/proto \
  --python_out=src \
  --grpc_python_out=src \
  gateway_plugin_server/proto/gateway/plugin/v1/plugin.proto
