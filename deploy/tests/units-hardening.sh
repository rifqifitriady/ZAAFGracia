#!/usr/bin/env bash
# Checks that every systemd unit that can hold secret material in memory disables core dumps and keeps the
# basic sandbox. It reads the unit files only: no root, no systemd. Usage: deploy/tests/units-hardening.sh
#
# systemd uses the last assignment of a setting, and a drop-in is read after its unit, so the value that
# counts is the last one in the [Service] section of the unit followed by its drop-ins (an empty assignment
# resets the setting). A later line that changes a required value fails the check.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
units=(gatewayd.service gatewayd-managed.service gateway-control.service gateway-distributor.service)
required=(LimitCORE=0 NoNewPrivileges=yes PrivateTmp=yes ProtectSystem=strict ProtectHome=yes)

# The final value of a [Service] setting over the given files, in order, or the word UNSET.
effective() {
  local key="$1"
  shift
  awk -v key="$key" '
    FNR == 1 { section = "" }
    /^[[:space:]]*\[/ { section = $0; gsub(/^[[:space:]]+|[[:space:]]+$/, "", section); next }
    section == "[Service]" {
      line = $0
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", line)
      if (index(line, key "=") == 1) { value = substr(line, length(key) + 2); seen = 1 }
    }
    END { print (seen ? value : "UNSET") }
  ' "$@"
}

status=0
for unit in "${units[@]}"; do
  file="$repo/deploy/vm/$unit"
  if [ ! -f "$file" ]; then
    echo "FAIL: $unit does not exist" >&2
    status=1
    continue
  fi
  files=("$file")
  if [ -d "$file.d" ]; then
    while IFS= read -r dropin; do
      files+=("$dropin")
    done < <(find "$file.d" -maxdepth 1 -name '*.conf' | LC_ALL=C sort)
  fi
  for line in "${required[@]}"; do
    key="${line%%=*}"
    want="${line#*=}"
    got="$(effective "$key" "${files[@]}")"
    if [ "$got" != "$want" ]; then
      echo "FAIL: $unit ends with $key=$got, not $want" >&2
      status=1
    fi
  done
done
[ "$status" -eq 0 ] && echo "units-hardening: ok"
exit "$status"
