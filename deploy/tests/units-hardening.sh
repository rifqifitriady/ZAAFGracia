#!/usr/bin/env bash
# Checks that every systemd unit that can hold secret material in memory disables core dumps and keeps the
# basic sandbox. It reads the unit files only: no root, no systemd. Usage: deploy/tests/units-hardening.sh
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
units=(gatewayd.service gatewayd-managed.service gateway-control.service gateway-distributor.service)
required=(LimitCORE=0 NoNewPrivileges=yes PrivateTmp=yes ProtectSystem=strict ProtectHome=yes)
status=0
for unit in "${units[@]}"; do
  file="$repo/deploy/vm/$unit"
  if [ ! -f "$file" ]; then
    echo "FAIL: $unit does not exist" >&2
    status=1
    continue
  fi
  for line in "${required[@]}"; do
    if ! grep -qx "$line" "$file"; then
      echo "FAIL: $unit lacks $line" >&2
      status=1
    fi
  done
done
[ "$status" -eq 0 ] && echo "units-hardening: ok"
exit "$status"
