#!/bin/sh
# Starts zaaf-console for the local-console E2E tests (playwright.local.config.ts):
# fresh state, the example config as base, the real gatewayd and the built console in dist/.
set -eu
web=$(cd "$(dirname "$0")/.." && pwd)
repo=$(cd "$web/../.." && pwd)
python=${ZAAF_CONSOLE_PYTHON:-$repo/python/local-console/.venv/bin/python}
gatewayd=${ZAAF_GATEWAYD:-$repo/target/release/gatewayd}
state="$web/.local-e2e-state"
rm -rf "$state"
exec "$python" -m zaaf_console \
  --config "$repo/examples/standalone/gateway.json" \
  --gatewayd "$gatewayd" \
  --state-dir "$state" \
  --port 8091 \
  --static-dir "$web/dist"
