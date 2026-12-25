#!/usr/bin/env bash
# Dry-run test of deploy/vm/install.sh for standalone and managed hosts. It needs neither root nor systemd and
# touches nothing outside a scratch directory: the script is copied with its absolute paths rewritten into the
# scratch directory, and systemctl, runuser, getent, groupadd, useradd, install and mv are stubs that log the calls
# that matter. Usage: deploy/tests/install-managed-dryrun.sh
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
sb="$(mktemp -d)"
trap 'rm -rf "$sb"' EXIT
export RUN_PLUGIN="$sb/run-plugin" # stands for /run/gateway-plugin, the directory of the plugin socket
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
if [ "$1" = restart ] && [ "$2" = "${STUB_RESTART_FAIL:-}" ]; then
  exit 1
fi
if [ "$1" = enable ] && [ "$2" = "${STUB_ENABLE_FAIL:-}" ]; then
  exit 1
fi
exit 0
STUB
cat >"$sb/stubs/runuser" <<'STUB'
#!/bin/sh
if [ "${STUB_NO_PY_EXEC:-0}" = 1 ] && [ "$2" = gateway-plugin ]; then
  case "$4" in */python3) exit 126 ;; esac
fi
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
  echo "${STUB_PY_TAG:-3.12}"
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
# `id -nG USER`: the groups of the plugin user (STUB_PLUGIN_GROUPS puts it into group gateway).
# shellcheck disable=SC2016  # the stub must expand STUB_PLUGIN_GROUPS when it runs, not when it is written
printf '#!/bin/sh\necho "${STUB_PLUGIN_GROUPS:-gateway-plugin}"\n' >"$sb/stubs/id"
chmod +x "$sb/stubs/"*

# A fake extracted release: the real install.sh and units, a stub binary that logs its arguments.
release="$sb/release"
mkdir -p "$sb/units" "$release/bin" "$release/deploy/vm" "$release/examples/standalone"
printf '0.2.0\n' >"$release/VERSION"
printf '{}\n' >"$release/examples/standalone/gateway-minimal.json"
# `check --managed` refuses an allowed root that does not exist, as the real one does.
# shellcheck disable=SC2016  # the stub must expand $* and $CALLS when it runs, not when it is written
printf '#!/bin/sh\necho "gatewayd $*" >>"$CALLS"\nif [ "$1 $2" = "check --managed" ] && grep -qF "$RUN_PLUGIN" "$3" && [ ! -d "$RUN_PLUGIN" ]; then\n  echo "allowed root $RUN_PLUGIN does not exist" >&2\n  exit 1\nfi\n' >"$release/bin/gatewayd"
chmod +x "$release/bin/gatewayd"
cp "$repo/deploy/vm/gatewayd.service" "$repo/deploy/vm/gatewayd-managed.service" "$release/deploy/vm/"
cp "$repo/deploy/vm/gateway-plugin.service" "$repo/deploy/vm/plugin-server.json" "$release/deploy/vm/"
mkdir -p "$release/deploy/vm/gatewayd.service.d" "$release/python/plugin-server" "$release/plugins/python/add-header"
cp "$repo/deploy/vm/gatewayd.service.d/python-plugins.conf" "$release/deploy/vm/gatewayd.service.d/"
mkdir -p "$release/deploy/vm/gatewayd-managed.service.d"
cp "$repo/deploy/vm/gatewayd-managed.service.d/python-plugins.conf" "$release/deploy/vm/gatewayd-managed.service.d/"
printf 'grpcio==0\n' >"$release/python/plugin-server/requirements.lock"
printf '[project]\n' >"$release/python/plugin-server/pyproject.toml"
mkdir -p "$release/python/plugin-server/src/gateway_plugin_server"
printf 'VALUE = 1\n' >"$release/python/plugin-server/src/gateway_plugin_server/__init__.py"
# shellcheck disable=SC2016  # \$EUID is install.sh's own text to match literally, not a variable here
sed -e "s#/opt/zaaf-gracia#$sb/opt#g" -e "s#/etc/systemd/system#$sb/units#g" \
  -e "s#/run/gateway-plugin#$RUN_PLUGIN#g" -e "s#/etc/gateway#$sb/etc#g" -e "s#/var/lib/gateway#$sb/state#g" \
  -e 's#\$EUID -ne 0#0 -ne 0#' "$repo/deploy/vm/install.sh" >"$release/deploy/vm/install.sh"
chmod +x "$release/deploy/vm/install.sh"
if grep -E "/(etc|opt|var|run)/(gateway|zaaf-gracia|systemd)" "$release/deploy/vm/install.sh" | grep -v "^#"; then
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
[[ ! -e "$RUN_PLUGIN" ]] || fail "a standalone install created the plugin runtime directory (the unit does that)"
[[ -f "$sb/etc-plugin/server.json" ]] || fail "server.json was not seeded"
[[ -f "$sb/units/gateway-plugin.service" ]] || fail "gateway-plugin.service was not installed"
[[ -f "$sb/units/gatewayd.service.d/python-plugins.conf" ]] || fail "the gatewayd drop-in was not installed"
called "python3 -m venv $sb/opt/releases/0.2.0/python/venv" || fail "no virtualenv was created"
grep -q 'venv-python -m pip install .*--require-hashes --only-binary=:all: -r .*requirements.lock' "$CALLS" || fail "the lock was not installed hash-checked"
grep -q 'venv-python -m pip install .*--no-deps --no-build-isolation --no-index' "$CALLS" || fail "the server package was not installed from the local sources only"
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

echo "== the release that is current is never rebuilt: a changed lock, a changed server source or another interpreter is refused (exit 4)"
venv_marker="$sb/opt/releases/0.2.0/python/venv/.marker"
: >"$venv_marker"
refused() { # refused <label> [VAR=value...]: install.sh --with-python-plugins exits 4 and leaves the running release alone
  local label="$1" rc=0
  shift
  : >"$CALLS"
  env "$@" PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
  [[ "$rc" -eq 4 ]] || { cat "$sb/out.log" >&2; fail "$label: exited $rc, not 4"; }
  grep -q 'is the running release' "$sb/out.log" || fail "$label: no message about the running release"
  [[ -e "$venv_marker" ]] || fail "$label: the virtualenv of the running release was removed"
  ! grep -q 'python3 -m venv\|restart\|enable' "$CALLS" || fail "$label: something was rebuilt or restarted"
}
printf 'grpcio==1\n' >"$release/python/plugin-server/requirements.lock"
refused "changed lock" STUB_X=1
printf 'grpcio==0\n' >"$release/python/plugin-server/requirements.lock"
printf 'VALUE = 2\n' >"$release/python/plugin-server/src/gateway_plugin_server/__init__.py"
refused "changed source" STUB_X=1
printf 'VALUE = 1\n' >"$release/python/plugin-server/src/gateway_plugin_server/__init__.py"
refused "other interpreter" STUB_PY_TAG=3.13

echo "== the release that is current keeps its plugin tree: a changed plugin is refused (exit 4), an unchanged tree is kept"
printf 'new\n' >"$release/plugins/python/add-header/plugin.py"
: >"$CALLS"
rc=0
PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 4 ]] || fail "a changed plugin tree exited $rc, not 4"
[[ ! -e "$sb/opt/releases/0.2.0/plugins/python/add-header/plugin.py" ]] || fail "the plugin tree of the running release was replaced"
! grep -q 'restart' "$CALLS" || fail "a service was restarted although the install was refused"
rm -f "$release/plugins/python/add-header/plugin.py"

echo "== an existing gateway-plugin.service means the upgrade refreshes the plugin server without the flag"
printf 'stale\n' >"$sb/units/gateway-plugin.service"
run python-upgrade
cmp -s "$release/deploy/vm/gateway-plugin.service" "$sb/units/gateway-plugin.service" || fail "the plugin unit was not refreshed"
called "systemctl restart gateway-plugin.service" || fail "the plugin server was not restarted on upgrade"

echo "== --with-python-plugins --no-start: units installed and enabled, nothing restarted"
run python-no-start --with-python-plugins --no-start
called "systemctl enable gateway-plugin.service" || fail "--no-start: gateway-plugin.service not enabled"
! grep -q 'restart' "$CALLS" || fail "--no-start: something was restarted"

echo "== an upgrade to a NEW version leaves the old release as it was and moves current"
rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin"
mkdir -p "$sb/units"
run first-release --with-python-plugins
: >"$sb/opt/releases/0.2.0/python/venv/.old-marker"
: >"$sb/opt/releases/0.2.0/plugins/.old-marker"
printf '0.3.0\n' >"$release/VERSION"
run new-release --with-python-plugins
[[ "$(readlink "$sb/opt/current")" == "$sb/opt/releases/0.3.0" ]] || fail "current does not name the new release"
[[ -e "$sb/opt/releases/0.2.0/python/venv/.old-marker" && -e "$sb/opt/releases/0.2.0/plugins/.old-marker" ]] || fail "the old release was touched"
called "python3 -m venv $sb/opt/releases/0.3.0/python/venv" || fail "no virtualenv for the new release"
called "systemctl restart gateway-plugin.service" || fail "the plugin server was not restarted on upgrade"

echo "== a failed plugin check stops the upgrade: current stays on the old release, which is untouched, and nothing restarts"
printf '0.4.0\n' >"$release/VERSION"
printf 'stale\n' >"$sb/units/gateway-plugin.service"
: >"$CALLS"
rc=0
STUB_CHECK_FAIL=1 PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "a failed plugin check exited $rc, not 1"
grep -q "plugin server check failed" "$sb/out.log" || fail "no message about the plugin check"
[[ "$(readlink "$sb/opt/current")" == "$sb/opt/releases/0.3.0" ]] || fail "current moved although the plugin check failed"
[[ -e "$sb/opt/releases/0.3.0/python/venv/.zaaf-stamp" ]] || fail "the running release lost its virtualenv"
! grep -q 'restart\|enable' "$CALLS" || fail "a service was touched although the plugin check failed"
[[ "$(cat "$sb/units/gateway-plugin.service")" == stale ]] || fail "the plugin unit was changed although the plugin check failed"
printf '0.2.0\n' >"$release/VERSION"

echo "== a failed plugin server restart does not skip the gatewayd restart; both are reported and the exit is non-zero"
rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin"
mkdir -p "$sb/units"
: >"$CALLS"
rc=0
STUB_RESTART_FAIL=gateway-plugin.service PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "a failed plugin server restart exited $rc, not 1"
grep -q 'gateway-plugin.service failed to restart' "$sb/out.log" || fail "the failed restart was not reported"
plugin_line="$(grep -nx 'systemctl restart gateway-plugin.service' "$CALLS" | cut -d: -f1)"
gateway_line="$(grep -nx 'systemctl restart gatewayd.service' "$CALLS" | cut -d: -f1)"
[[ -n "$plugin_line" && -n "$gateway_line" && "$plugin_line" -lt "$gateway_line" ]] || fail "gatewayd was not restarted after the failed plugin server restart"
[[ "$(readlink "$sb/opt/current")" == "$sb/opt/releases/0.2.0" ]] || fail "current did not move"
rc=0
STUB_RESTART_FAIL=gatewayd.service PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "a failed gatewayd restart exited $rc, not 1"
grep -q 'gatewayd.service failed to restart' "$sb/out.log" || fail "the failed gatewayd restart was not reported"

echo "== an existing gateway-plugin user that is in group gateway is refused (exit 3) before anything moves"
rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin"
mkdir -p "$sb/units"
: >"$CALLS"
rc=0
STUB_PLUGIN_GROUPS="gateway-plugin gateway" PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 3 ]] || fail "a plugin user in group gateway exited $rc, not 3"
grep -q 'must not be in group gateway' "$sb/out.log" || fail "no message about the group"
[[ ! -e "$sb/opt/current" && ! -e "$sb/opt/releases" ]] || fail "something was installed although the plugin user is in group gateway"

echo "== a python3 the plugin user cannot run is refused (exit 3) before the virtualenv is built"
: >"$CALLS"
rc=0
STUB_NO_PY_EXEC=1 PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 3 ]] || fail "an unusable python3 exited $rc, not 3"
grep -q 'cannot run' "$sb/out.log" || fail "no message about the interpreter"
! grep -q 'python3 -m venv' "$CALLS" || fail "a virtualenv was built with an interpreter the plugin user cannot run"
[[ ! -e "$sb/opt/current" ]] || fail "current moved"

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

echo "== --managed --with-python-plugins: plugin unit, plugin check and the drop-in of the managed unit; no standalone unit"
rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin" "${sb:?}/run-plugin"
mkdir -p "$sb/units"
run managed-python --managed --with-python-plugins
[[ -f "$sb/units/gatewayd-managed.service" && -f "$sb/units/gateway-plugin.service" ]] || fail "managed+python: a unit was not installed"
cmp -s "$release/deploy/vm/gatewayd-managed.service.d/python-plugins.conf" "$sb/units/gatewayd-managed.service.d/python-plugins.conf" || fail "managed+python: the managed drop-in was not installed"
[[ ! -e "$sb/units/gatewayd.service" && ! -e "$sb/units/gatewayd.service.d" ]] || fail "managed+python: the standalone unit or its drop-in was installed"
[[ -f "$sb/etc-plugin/server.json" ]] || fail "managed+python: server.json was not seeded"
[[ ! -e "$sb/etc/gateway.json" ]] || fail "managed+python: gateway.json was seeded"
grep -q "gateway_plugin_server.main --check --config $sb/etc-plugin/server.json --plugin-dir $sb/opt/releases/0.2.0/plugins/python" "$CALLS" || fail "managed+python: the plugin check did not run against the new release"
called "systemctl enable gateway-plugin.service" || fail "managed+python: gateway-plugin.service not enabled"
! called "systemctl enable gatewayd-managed.service" || fail "managed+python: the installer enabled the managed unit"
! grep -q 'gatewayd.service' "$CALLS" || fail "managed+python: the standalone unit was touched"
grep -q 'files.allowed_roots' "$sb/out.log" || fail "managed+python: no hint about allowed roots"
[[ -d "$RUN_PLUGIN" ]] || fail "managed+python: the plugin runtime directory was not created"

echo "== a bootstrap file that lists the plugin socket directory is checked after the installer created it; no hint then"
rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin" "${sb:?}/run-plugin"
mkdir -p "$sb/units" "$sb/etc"
printf '{"files":{"allowed_roots":["%s"]}}\n' "$RUN_PLUGIN" >"$sb/etc/bootstrap.json"
if "$release/bin/gatewayd" check --managed "$sb/etc/bootstrap.json" 2>/dev/null; then
  fail "the stub accepted a root that does not exist, so this scenario would prove nothing"
fi
run managed-python-root-listed --managed --with-python-plugins
called "gatewayd check --managed $sb/etc/bootstrap.json" || fail "managed+python: the bootstrap was not checked"
[[ -d "$RUN_PLUGIN" ]] || fail "managed+python: the runtime directory was not created before the bootstrap check"
! grep -q 'files.allowed_roots' "$sb/out.log" || fail "managed+python: a hint was printed although the bootstrap lists the root"

echo "== the hint is withheld only for an exact entry: a longer path that starts with the directory does not count"
printf '{"files":{"allowed_roots":["%s-old","%s/sub"]}}\n' "$RUN_PLUGIN" "$RUN_PLUGIN" >"$sb/etc/bootstrap.json"
run managed-python-lookalike-root --managed --with-python-plugins
grep -q 'files.allowed_roots' "$sb/out.log" || fail "managed+python: no hint although the bootstrap lists only longer paths"
grep -q 'systemctl restart gatewayd-managed' "$sb/out.log" || fail "managed+python: the hint does not say that the node must be restarted"
printf '{"files":{"allowed_roots":["%s/"]}}\n' "$RUN_PLUGIN" >"$sb/etc/bootstrap.json"
run managed-python-slash-root --managed --with-python-plugins
! grep -q 'files.allowed_roots' "$sb/out.log" || fail "managed+python: a hint was printed although the bootstrap lists the directory with a trailing slash"

echo "== managed upgrade with the plugin server: the plugin server is restarted before the managed unit"
printf '{}\n' >"$sb/etc/bootstrap.json"
STUB_MANAGED_ENABLED=1 run managed-python-upgrade
plugin_line="$(grep -nx 'systemctl restart gateway-plugin.service' "$CALLS" | cut -d: -f1)"
managed_line="$(grep -nx 'systemctl restart gatewayd-managed.service' "$CALLS" | cut -d: -f1)"
[[ -n "$plugin_line" && -n "$managed_line" && "$plugin_line" -lt "$managed_line" ]] || fail "managed+python: the plugin server was not restarted before the managed unit"
called "gatewayd check --managed $sb/etc/bootstrap.json" || fail "managed+python: bootstrap not checked"

echo "== managed: a failed plugin check stops the upgrade: current, units and drop-in stay as they were and nothing restarts"
printf '0.5.0\n' >"$release/VERSION"
printf 'stale\n' >"$sb/units/gateway-plugin.service"
printf 'stale\n' >"$sb/units/gatewayd-managed.service"
printf 'stale\n' >"$sb/units/gatewayd-managed.service.d/python-plugins.conf"
: >"$CALLS"
rc=0
STUB_MANAGED_ENABLED=1 STUB_CHECK_FAIL=1 PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --managed --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "managed: a failed plugin check exited $rc, not 1"
grep -q "plugin server check failed" "$sb/out.log" || fail "managed: no message about the plugin check"
[[ "$(readlink "$sb/opt/current")" == "$sb/opt/releases/0.2.0" ]] || fail "managed: current moved although the plugin check failed"
! grep -q 'restart\|enable\|daemon-reload' "$CALLS" || fail "managed: a service was touched although the plugin check failed"
for unit in gateway-plugin.service gatewayd-managed.service gatewayd-managed.service.d/python-plugins.conf; do
  [[ "$(cat "$sb/units/$unit")" == stale ]] || fail "managed: $unit was changed although the plugin check failed"
done
printf '0.2.0\n' >"$release/VERSION"

echo "== a failed plugin server restart does not skip the managed restart; both are reported and the exit is non-zero"
: >"$CALLS"
rc=0
STUB_MANAGED_ENABLED=1 STUB_RESTART_FAIL=gateway-plugin.service PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "a failed plugin server restart on a managed node exited $rc, not 1"
grep -q 'gateway-plugin.service failed to restart' "$sb/out.log" || fail "managed+python: the failed restart was not reported"
called "systemctl restart gatewayd-managed.service" || fail "managed+python: the managed unit was not restarted after the failed plugin restart"
grep -q 'systemctl reload gatewayd-managed' "$sb/out.log" || fail "managed+python: no recovery step after the failed plugin restart"
rc=0
STUB_MANAGED_ENABLED=1 STUB_RESTART_FAIL=gatewayd-managed.service PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "a failed managed restart exited $rc, not 1"
grep -q 'gatewayd-managed.service failed to restart' "$sb/out.log" || fail "managed+python: the failed managed restart was not reported"
! grep -q 'systemctl reload gatewayd-managed' "$sb/out.log" || fail "managed+python: a recovery step for the plugin server was printed although only the managed restart failed"

echo "== --managed --with-python-plugins --no-start: units and drop-in installed, nothing restarted"
run managed-python-no-start --managed --with-python-plugins --no-start
! grep -q 'restart' "$CALLS" || fail "managed+python --no-start: something was restarted"

echo "== --no-start with the root already listed: no allowed-root hint, but the running node is still told to restart"
printf '{"files":{"allowed_roots":["%s"]}}\n' "$RUN_PLUGIN" >"$sb/etc/bootstrap.json"
run managed-python-no-start-listed --managed --with-python-plugins --no-start
! grep -q 'files.allowed_roots' "$sb/out.log" || fail "managed+python --no-start: a hint was printed although the bootstrap lists the root"
grep -q 'systemctl restart gatewayd-managed' "$sb/out.log" || fail "managed+python --no-start: no reminder that a running node must be restarted"
run managed-python-start-listed --managed --with-python-plugins
! grep -q 'systemctl restart gatewayd-managed' "$sb/out.log" || fail "managed+python: a restart reminder was printed although the node was restarted and the root is listed"

echo "== a plugin unit that cannot be enabled is reported, the node is still restarted and the install exits 1"
rc=0
STUB_MANAGED_ENABLED=1 STUB_ENABLE_FAIL=gateway-plugin.service PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --managed --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "a failed enable exited $rc, not 1"
grep -q 'gateway-plugin.service could not be enabled' "$sb/out.log" || fail "managed+python: the failed enable was not reported"
called "systemctl restart gateway-plugin.service" || fail "managed+python: the plugin server was not restarted after the failed enable"
called "systemctl restart gatewayd-managed.service" || fail "managed+python: the managed unit was not restarted after the failed enable"
[[ "$(readlink "$sb/opt/current")" == "$sb/opt/releases/0.2.0" ]] || fail "managed+python: current does not name the new release after the failed enable"
rm -rf "${sb:?}/units/gatewayd-managed.service" "${sb:?}/units/gatewayd-managed.service.d"  # back to a standalone host
: >"$CALLS"
rc=0
STUB_ENABLE_FAIL=gateway-plugin.service PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
[[ "$rc" -eq 1 ]] || fail "standalone: a failed enable exited $rc, not 1"
grep -q 'gateway-plugin.service could not be enabled' "$sb/out.log" || fail "standalone: the failed enable was not reported"
called "systemctl restart gatewayd.service" || fail "standalone: gatewayd was not restarted after the failed enable"

echo "== a managed tarball without the managed drop-in stops the install (exit 3)"
mv "$release/deploy/vm/gatewayd-managed.service.d/python-plugins.conf" "$sb/managed-dropin.hold"
rc=0
PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --managed --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
mv "$sb/managed-dropin.hold" "$release/deploy/vm/gatewayd-managed.service.d/python-plugins.conf"
[[ "$rc" -eq 3 ]] || fail "a tarball without the managed drop-in exited $rc, not 3"
grep -q 'gatewayd-managed.service.d/python-plugins.conf' "$sb/out.log" || fail "no message naming the missing drop-in"
echo "install.sh dry-run: all checks passed"
