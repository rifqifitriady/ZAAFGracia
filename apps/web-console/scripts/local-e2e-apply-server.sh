#!/bin/sh
# Starts a real gatewayd (admin socket) and zaaf-console in apply mode for the apply E2E tests
# (playwright.apply.config.ts). The work is in local-e2e-apply-server.py; this wrapper finds the venv.
set -eu
web=$(cd "$(dirname "$0")/.." && pwd)
repo=$(cd "$web/../.." && pwd)
python=${ZAAF_CONSOLE_PYTHON:-$repo/python/local-console/.venv/bin/python}
exec "$python" "$web/scripts/local-e2e-apply-server.py"
