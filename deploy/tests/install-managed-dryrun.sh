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
# python3 for --with-python-plugins: `-c` is the version probe (STUB_PY_OLD=1 makes it fail), `-m venv DIR` makes a
# virtualenv whose python only logs its arguments (STUB_CHECK_FAIL=1 makes its --check fail); sha256sum is GNU
# coreutils, macOS has shasum.
cat >"$sb/stubs/python3" <<'STUB'
#!/bin/sh
echo "python3 $*" >>"$CALLS"
if [ "$1" = -c ]; then
  [ "${STUB_PY_OLD:-0}" = 0 ]
  exit $?
fi
if [ "$1" = -m ] && [ "$2" = venv ]; then
  mkdir -p "$3/bin"
  printf '#!/bin/sh\necho "venv-python $*" >>"$CALLS"\n[ "${STUB_CHECK_FAIL:-0}" = 0 ] || case "$*" in *--check*) exit 1 ;; esac\n' >"$3/bin/python"
  chmod +x "$3/bin/python"
fi
exit 0
STUB
printf '#!/bin/sh\nshasum -a 256 "$@"\n' >"$sb/stubs/sha256sum"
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
cp "$repo/deploy/vm/gateway-plugin.service" "$repo/deploy/vm/plugin-server.json" "$release/deploy/vm/"
mkdir -p "$release/deploy/vm/gatewayd.service.d" "$release/python/plugin-server" "$release/plugins/python/add-header"
cp "$repo/deploy/vm/gatewayd.service.d/python-plugins.conf" "$release/deploy/vm/gatewayd.service.d/"
printf 'grpcio==0\n' >"$release/python/plugin-server/requirements.lock"
printf '[project]\n' >"$release/python/plugin-server/pyproject.toml"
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

echo "== standalone without --with-python-plugins: no plugin user, venv, unit or drop-in"
rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state"
mkdir -p "$sb/units"
run no-python
[[ ! -e "$sb/units/gateway-plugin.service" && ! -e "$sb/etc-plugin" ]] || fail "plugin files appeared without the flag"
! grep -q 'python3\|venv-python\|gateway-plugin' "$CALLS" || fail "the plugin server was touched without the flag"

echo "== --with-python-plugins: venv, seeded server.json, check before the switch, units, plugin server restarted first"
run python --with-python-plugins
[[ -f "$sb/etc-plugin/server.json" ]] || fail "server.json was not seeded"
[[ -f "$sb/units/gateway-plugin.service" ]] || fail "gateway-plugin.service was not installed"
[[ -f "$sb/units/gatewayd.service.d/python-plugins.conf" ]] || fail "the gatewayd drop-in was not installed"
called "python3 -m venv $sb/opt/releases/0.2.0/python/venv" || fail "no virtualenv was created"
grep -q 'venv-python -m pip install .*--require-hashes --only-binary=:all: -r .*requirements.lock' "$CALLS" || fail "the lock was not installed hash-checked"
grep -q 'venv-python -m pip install .*--no-deps --no-build-isolation' "$CALLS" || fail "the server package was not installed"
grep -q "venv-python -I -m gateway_plugin_server.main --check --config $sb/etc-plugin/server.json --plugin-dir $sb/opt/releases/0.2.0/plugins/python" "$CALLS" || fail "the plugin check did not run against the new release"
called "systemctl enable gateway-plugin.service" || fail "gateway-plugin.service not enabled"
plugin_line="$(grep -nx 'systemctl restart gateway-plugin.service' "$CALLS" | cut -d: -f1)"
gateway_line="$(grep -nx 'systemctl restart gatewayd.service' "$CALLS" | cut -d: -f1)"
[[ -n "$plugin_line" && -n "$gateway_line" && "$plugin_line" -lt "$gateway_line" ]] || fail "the plugin server was not restarted before gatewayd"
check_line="$(grep -n 'gateway_plugin_server.main --check' "$CALLS" | head -1 | cut -d: -f1)"
[[ -n "$check_line" && "$check_line" -lt "$plugin_line" ]] || fail "the plugin check did not run before the services were restarted"
[[ "$(cat "$sb/opt/releases/0.2.0/python/venv/.zaaf-stamp")" == *-0.2.0 ]] || fail "the virtualenv was not stamped"

echo "== a second run of the same release keeps the venv and an edited server.json"
printf '{"edited": true}\n' >"$sb/etc-plugin/server.json"
run python-again --with-python-plugins
! grep -q 'python3 -m venv' "$CALLS" || fail "the virtualenv was rebuilt for an unchanged release"
grep -q edited "$sb/etc-plugin/server.json" || fail "server.json was overwritten"

echo "== a changed lock rebuilds the virtualenv"
printf 'grpcio==1\n' >"$release/python/plugin-server/requirements.lock"
run python-lock-changed --with-python-plugins
called "python3 -m venv $sb/opt/releases/0.2.0/python/venv" || fail "the virtualenv was not rebuilt for a changed lock"
printf 'grpcio==0\n' >"$release/python/plugin-server/requirements.lock"

echo "== an existing gateway-plugin.service means the upgrade refreshes the plugin server without the flag"
printf 'stale\n' >"$sb/units/gateway-plugin.service"
run python-upgrade
cmp -s "$release/deploy/vm/gateway-plugin.service" "$sb/units/gateway-plugin.service" || fail "the plugin unit was not refreshed"
called "systemctl restart gateway-plugin.service" || fail "the plugin server was not restarted on upgrade"

echo "== --with-python-plugins --no-start: units installed and enabled, nothing restarted"
run python-no-start --with-python-plugins --no-start
called "systemctl enable gateway-plugin.service" || fail "--no-start: gateway-plugin.service not enabled"
! grep -q 'restart' "$CALLS" || fail "--no-start: something was restarted"

echo "== a failed plugin check stops the install before current moves and before any restart"
rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin"
mkdir -p "$sb/units"
: >"$CALLS"
rc=0
STUB_CHECK_FAIL=1 PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "a failed plugin check exited $rc, not 1"
grep -q "plugin server check failed" "$sb/out.log" || fail "no message about the plugin check"
[[ ! -e "$sb/opt/current" ]] || fail "current moved although the plugin check failed"
! grep -q 'restart\|enable' "$CALLS" || fail "a service was touched although the plugin check failed"
[[ ! -e "$sb/units/gateway-plugin.service" ]] || fail "the plugin unit was installed although the plugin check failed"

echo "== python3 older than 3.12 stops the install before anything moves (exit 3)"
rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin"
mkdir -p "$sb/units"
: >"$CALLS"
rc=0
STUB_PY_OLD=1 PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 3 ]] || fail "an old python3 exited $rc, not 3"
grep -q 'needs python3 >= 3.12' "$sb/out.log" || fail "no message about python3"
[[ ! -e "$sb/opt/current" ]] || fail "current moved although python3 was too old"

echo "== a tarball without the plugin server files stops the install (exit 3)"
mv "$release/deploy/vm/plugin-server.json" "$sb/plugin-server.json.hold"
rc=0
PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
mv "$sb/plugin-server.json.hold" "$release/deploy/vm/plugin-server.json"
[[ "$rc" -eq 3 ]] || fail "a tarball without plugin files exited $rc, not 3"
grep -q 'plugin-server.json' "$sb/out.log" || fail "no message naming the missing file"

echo "== --managed with --with-python-plugins is refused (exit 2)"
rc=0
PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --managed --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 2 ]] || fail "managed plus python exited $rc, not 2"
grep -q 'not supported on a managed node' "$sb/out.log" || fail "no message about managed"
echo "install.sh dry-run: all checks passed"
