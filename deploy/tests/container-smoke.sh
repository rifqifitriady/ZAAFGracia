#!/usr/bin/env bash
# Builds the gateway image from a staged binary and checks it runs read-only,
# as a non-root user, reports healthy and drains on stop.
# Usage: deploy/tests/container-smoke.sh path/to/gatewayd TAG
set -euo pipefail

binary="$1" tag="$2"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ctx="$(mktemp -d)"
name="zaaf-smoke-$$"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$ctx"; }
trap cleanup EXIT
fail() { echo "FAIL: $*" >&2; docker logs "$name" >&2 || true; exit 1; }

install -m 0755 "$binary" "$ctx/gatewayd"
docker build -f "$repo/deploy/Dockerfile.gatewayd" -t "$tag" "$ctx"

docker run -d --name "$name" --read-only \
  --tmpfs /run/gateway:mode=0750,uid=10001,gid=10001 \
  -v "$repo/deploy/tests/container-gateway.json:/etc/gateway/gateway.json:ro" \
  -p 127.0.0.1:18080:8080 --stop-timeout 75 "$tag" >/dev/null

for _ in $(seq 1 60); do
  health="$(docker inspect -f '{{.State.Health.Status}}' "$name")"
  [[ "$health" == healthy ]] && break
  [[ "$(docker inspect -f '{{.State.Running}}' "$name")" == true ]] || fail "container exited"
  sleep 2
done
[[ "$health" == healthy ]] || fail "not healthy: $health"
[[ "$(docker exec "$name" id -u)" == 10001 ]] || fail "not running as uid 10001"
# `healthy` is a liveness answer, so give the listener a moment to accept.
code=000
for _ in $(seq 1 10); do
  code="$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: nomatch.localhost' http://127.0.0.1:18080/ || true)"
  [[ "$code" == 404 ]] && break
  sleep 1
done
[[ "$code" == 404 ]] || fail "unmatched host got $code"

docker exec "$name" gatewayd reload --socket /run/gateway/admin.sock >/dev/null || fail "reload over the admin socket"
[[ "$(docker inspect -f '{{.State.Health.Status}}' "$name")" == healthy ]] || fail "unhealthy after reload"

start=$(date +%s)
docker stop "$name" >/dev/null
elapsed=$(($(date +%s) - start))
((elapsed <= 65)) || fail "stop took ${elapsed}s (expected 55-60 s)"
[[ "$(docker inspect -f '{{.State.ExitCode}}' "$name")" == 0 ]] || fail "non-zero exit on SIGTERM"
echo "container-smoke: passed ($tag)"
