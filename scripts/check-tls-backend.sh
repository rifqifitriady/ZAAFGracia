#!/usr/bin/env bash
# One TLS backend for the gateway (ADR-002, C2 spec §4): OpenSSL only. Fails when rustls, ring,
# aws-lc, native-tls, BoringSSL bindings (boring, quiche) or s2n appear anywhere in the normal
# dependency tree of gatewayd or gateway-distribution, on any target, with default features and
# with --all-features. gateway-distribution is checked on its own as well because gatewayd does
# not depend on it until managed mode is wired in.
#
# `cargo tree -i` exits 101 with "did not match any packages" when the crate is absent; any other
# result is a failure. The fixed list cannot be shortened: TLS_BACKEND_EXTRA_DENYLIST only adds
# crates (the self-test in rust.yml adds one that is present and expects a failure).
set -euo pipefail
cd "$(dirname "$0")/.."

denylist=(rustls ring aws-lc-rs aws-lc-sys native-tls boring boring-sys s2n-tls s2n-tls-sys quiche)
read -r -a extra <<<"${TLS_BACKEND_EXTRA_DENYLIST:-}"
if [ "${#extra[@]}" -gt 0 ]; then
  denylist+=("${extra[@]}")
fi
if [ "${#denylist[@]}" -eq 0 ]; then
  echo "the TLS backend denylist is empty" >&2
  exit 1
fi

status=0
for package in gatewayd gateway-distribution; do
  for features in default all; do
    for crate in "${denylist[@]}"; do
      args=(tree --locked -p "$package" -e normal --target all -i "$crate")
      if [ "$features" = all ]; then
        args+=(--all-features)
      fi
      if out=$(cargo "${args[@]}" 2>&1); then
        echo "forbidden TLS crate in $package's dependency tree ($features features): $crate" >&2
        echo "$out" >&2
        status=1
      elif ! grep -q "did not match any packages" <<<"$out"; then
        echo "cargo tree failed while checking $crate in $package ($features features):" >&2
        echo "$out" >&2
        status=1
      fi
    done
  done
done
if [ "$status" -eq 0 ]; then
  echo "gatewayd and gateway-distribution have one TLS backend (OpenSSL)"
fi
exit "$status"
