#!/usr/bin/env bash
# One TLS backend for gatewayd (ADR-002, C2 spec §4): OpenSSL only. Fails when rustls, ring,
# aws-lc, native-tls or BoringSSL bindings appear anywhere in gatewayd's normal dependency tree,
# on any target. `cargo tree -i` exits 101 with "did not match any packages" when the crate is
# absent; any other result is a failure. TLS_BACKEND_DENYLIST replaces the list (self-test only).
set -euo pipefail
cd "$(dirname "$0")/.."
status=0
for crate in ${TLS_BACKEND_DENYLIST:-rustls ring aws-lc-rs aws-lc-sys native-tls boring boring-sys}; do
  if out=$(cargo tree --locked -p gatewayd -e normal --target all -i "$crate" 2>&1); then
    echo "forbidden TLS crate in gatewayd's dependency tree: $crate" >&2
    echo "$out" >&2
    status=1
  elif ! grep -q "did not match any packages" <<<"$out"; then
    echo "cargo tree failed while checking $crate:" >&2
    echo "$out" >&2
    status=1
  fi
done
if [ "$status" -eq 0 ]; then
  echo "gatewayd has one TLS backend (OpenSSL)"
fi
exit "$status"
