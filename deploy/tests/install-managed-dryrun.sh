#!/usr/bin/env bash
# Dry-run test of deploy/vm/install.sh for standalone and managed hosts. It needs neither root nor systemd and
# touches nothing outside a scratch directory: the script is copied with its absolute paths rewritten into the
# scratch directory, and systemctl, runuser, getent, groupadd, useradd, install and mv are stubs that log the calls
# that matter. Usage: deploy/tests/install-managed-dryrun.sh
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
sb="$(mktemp -d)"
trap 'rm -rf "$sb"' EXIT
fail() { echo "FAIL: $*" >&2; echo "--- call log" >&2; cat "$sb/calls.log" >&2 || true; exit 1; }

# The stubs. `install` drops -o/-g (no root here) and `mv -T` falls back to BSD `-h` on macOS; everything else only logs.
mkdir -p "$sb/stubs"
for name in groupadd useradd getent; do
  printf '#!/bin/sh\nexit 0\n' >"$sb/stubs/$name"
done
cat >"$sb/stubs/systemctl" <<'STUB'
#!/bin/sh
echo "systemctl $*" >>"$CALLS"
if [ "$1" = is-enabled ]; then
  [ "${STUB_MANAGED_ENABLED:-0}" = 1 ]
  exit $?
fi
exit 0
STUB
cat >"$sb/stubs/runuser" <<'STUB'
#!/bin/sh
shift 3 # runuser -u gateway --
exec "$@"
STUB
cat >"$sb/stubs/install" <<'STUB'
#!/bin/sh
args=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o | -g) shift 2 ;;
    *) args="$args $1"; shift ;;
  esac
done
# shellcheck disable=SC2086
exec /usr/bin/install $args
STUB
cat >"$sb/stubs/mv" <<'STUB'
#!/bin/sh
if [ "$1" = -T ]; then
  shift
  # GNU mv has -T; BSD/macOS mv spells "do not follow a symlink at the target" -h.
  /bin/mv -T "$@" 2>/dev/null && exit 0
  exec /bin/mv -fh "$@"
fi
exec /bin/mv "$@"
STUB
chmod +x "$sb/stubs/"*

# A fake extracted release: the real install.sh and units, a stub binary that logs its arguments.
release="$sb/release"
mkdir -p "$sb/units" "$release/bin" "$release/deploy/vm" "$release/examples/standalone"
printf '0.2.0\n' >"$release/VERSION"
printf '{}\n' >"$release/examples/standalone/gateway-minimal.json"
# shellcheck disable=SC2016  # the stub must expand $* and $CALLS when it runs, not when it is written
printf '#!/bin/sh\necho "gatewayd $*" >>"$CALLS"\n' >"$release/bin/gatewayd"
chmod +x "$release/bin/gatewayd"
cp "$repo/deploy/vm/gatewayd.service" "$repo/deploy/vm/gatewayd-managed.service" "$release/deploy/vm/"
# shellcheck disable=SC2016  # \$EUID is install.sh's own text to match literally, not a variable here
sed -e "s#/opt/zaaf-gracia#$sb/opt#g" -e "s#/etc/systemd/system#$sb/units#g" \
  -e "s#/etc/gateway#$sb/etc#g" -e "s#/var/lib/gateway#$sb/state#g" \
  -e 's#\$EUID -ne 0#0 -ne 0#' "$repo/deploy/vm/install.sh" >"$release/deploy/vm/install.sh"
chmod +x "$release/deploy/vm/install.sh"
if grep -E "/(etc|opt|var)/(gateway|zaaf-gracia|systemd)" "$release/deploy/vm/install.sh" | grep -v "^#"; then
  fail "a real system path survived the rewrite"
fi

export CALLS="$sb/calls.log"
run() { # run <label> [install.sh arguments...]: a fresh call log, then the installer with the stubs first on PATH
  local label="$1"
  shift
  : >"$CALLS"
  PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" "$@" >"$sb/out.log" 2>&1 || { cat "$sb/out.log" >&2; fail "$label: install.sh failed"; }
}
called() { grep -qxF "$1" "$CALLS"; }

echo "== standalone install: seeds gateway.json, enables and restarts gatewayd.service"
run standalone
[[ -f "$sb/etc/gateway.json" ]] || fail "gateway.json was not seeded"
[[ -f "$sb/units/gatewayd.service" ]] || fail "gatewayd.service was not installed"
called "systemctl enable gatewayd.service" || fail "standalone: gatewayd.service not enabled"
called "systemctl restart gatewayd.service" || fail "standalone: gatewayd.service not restarted"
called "gatewayd check --config $sb/etc/gateway.json" || fail "standalone: gateway.json not checked"
[[ ! -e "$sb/units/gatewayd-managed.service" ]] || fail "standalone: a managed unit appeared"

echo "== standalone --no-start: enables but does not restart"
run standalone-no-start --no-start
called "systemctl enable gatewayd.service" || fail "--no-start: not enabled"
! called "systemctl restart gatewayd.service" || fail "--no-start: restarted"

rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state"
mkdir -p "$sb/units"
echo "== first managed install (--managed): no gateway.json, no standalone unit, managed unit refreshed, nothing started"
run managed-first --managed
[[ ! -e "$sb/etc/gateway.json" ]] || fail "managed: gateway.json was seeded"
[[ ! -e "$sb/units/gatewayd.service" ]] || fail "managed: gatewayd.service was installed"
[[ -f "$sb/units/gatewayd-managed.service" ]] || fail "managed: gatewayd-managed.service was not installed"
! grep -q 'gatewayd.service' "$CALLS" || fail "managed: the standalone unit was touched"
! grep -q 'gatewayd check' "$CALLS" || fail "managed: a check ran although there is no bootstrap file yet"
! called "systemctl restart gatewayd-managed.service" || fail "managed: restarted before it was enabled"
grep -q 'not enabled yet' "$sb/out.log" || fail "managed: no hint about enabling the unit"

echo "== managed upgrade (unit exists, enabled, bootstrap present): checks the bootstrap, restarts only the managed unit"
printf '{}\n' >"$sb/etc/bootstrap.json"
printf 'stale\n' >"$sb/units/gatewayd-managed.service"
STUB_MANAGED_ENABLED=1 run managed-upgrade
cmp -s "$release/deploy/vm/gatewayd-managed.service" "$sb/units/gatewayd-managed.service" || fail "managed unit not refreshed"
[[ ! -e "$sb/etc/gateway.json" ]] || fail "upgrade: gateway.json was seeded"
[[ ! -e "$sb/units/gatewayd.service" ]] || fail "upgrade: gatewayd.service was installed"
! grep -q 'gatewayd.service' "$CALLS" || fail "upgrade: the standalone unit was enabled or restarted"
called "gatewayd check --managed $sb/etc/bootstrap.json" || fail "upgrade: bootstrap not checked"
called "systemctl restart gatewayd-managed.service" || fail "upgrade: managed unit not restarted"
! called "systemctl enable gatewayd-managed.service" || fail "upgrade: the installer must not enable the managed unit"

echo "== managed upgrade with --no-start: unit refreshed, no restart"
run managed-no-start --no-start
! grep -q 'restart' "$CALLS" || fail "--no-start: something was restarted"
echo "install.sh dry-run: all checks passed"
