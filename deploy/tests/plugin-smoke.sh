#!/usr/bin/env bash
# Scripted VM test of the Python plugin server install (C4 spec sections 5.1 to 5.4 and 15, items 10-11).
# Runs on a disposable Linux host with systemd as PID 1, python3 >= 3.12 with venv, network access for pip and
# passwordless sudo (GitHub ubuntu-24.04 runners). Never run it on a host you care about.
# Usage: deploy/tests/plugin-smoke.sh path/to/zaaf-gracia-X.Y.Z-linux-ARCH.tar.gz
# It starts from a host with no ZAAF Gracia install (vm-smoke.sh ends with uninstall.sh --purge) and ends the same way.
# After a failed run the exit trap puts the server configuration and the drop-ins it added back; run
# `sudo deploy/vm/uninstall.sh --purge` before running the script again.
set -eEuo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: $0 path/to/zaaf-gracia-X.Y.Z-linux-ARCH.tar.gz" >&2
  exit 2
fi
tarball="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
work="$(mktemp -d)"
operator_dropin=/etc/systemd/system/gatewayd.service.d/operator.conf
network_dropin=/etc/systemd/system/gateway-plugin.service.d/network.conf
restore_config=0
# On the way out, also after a failure: the good server.json comes back while a step has replaced it, and the
# drop-ins the script added are removed, so that a rerun does not fail on leftovers.
cleanup() {
  if [[ "$restore_config" == 1 && -f "$work/good.json" ]]; then
    sudo cp "$work/good.json" /etc/gateway-plugin/server.json 2>/dev/null || true
    sudo systemctl reset-failed gateway-plugin 2>/dev/null || true
    sudo systemctl start gateway-plugin 2>/dev/null || true
  fi
  sudo rm -f "$operator_dropin" "$network_dropin" 2>/dev/null || true
  sudo rmdir /etc/systemd/system/gateway-plugin.service.d 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT
fail() {
  echo "FAIL: $*" >&2
  sudo journalctl -u gateway-plugin -u gatewayd --no-pager -n 60 >&2 || true
  exit 1
}
step() { echo "== $*"; }
# A failure outside an explicit `|| fail` (for example install.sh itself) dumps the journal too.
trap 'fail "unexpected failure at line $LINENO"' ERR

# Nothing below needs the caller's directory, and the service users must not be asked to enter it.
cd /

plugin_pid() { systemctl show -p MainPID --value gateway-plugin; }
gatewayd_pid() { systemctl show -p MainPID --value gatewayd; }
socket=/run/gateway-plugin/enrich.sock
plugin_python=/opt/zaaf-gracia/current/python/venv/bin/python

# Connects to the socket as the user the given command prefix runs as (for example `sudo -u nobody`): exit 0
# connected, 3 permission denied, 4 anything else.
reach() {
  "$@" python3 -c '
import socket
import sys

sock = socket.socket(socket.AF_UNIX)
try:
    sock.connect(sys.argv[1])
except PermissionError:
    sys.exit(3)
except OSError:
    sys.exit(4)
' "$socket"
}

# Waits up to $2 seconds for the main PID of gateway-plugin to differ from $1 (and not be 0), then for it to be active.
wait_restarted() {
  local old="$1" limit="$2" pid
  for _ in $(seq 1 "$limit"); do
    pid="$(plugin_pid)"
    if [[ "$pid" != "$old" && "$pid" != 0 ]]; then
      break
    fi
    sleep 1
  done
  [[ "$pid" != "$old" && "$pid" != 0 ]] || return 1
  for _ in $(seq 1 15); do
    if systemctl is-active --quiet gateway-plugin; then
      return 0
    fi
    sleep 1
  done
  return 1
}

tar -xzf "$tarball" -C "$work"
release="$(find "$work" -mindepth 1 -maxdepth 1 -type d | head -1)"
version="$(cat "$release/VERSION")"

step "install with --with-python-plugins"
sudo "$release/deploy/vm/install.sh" --with-python-plugins
systemctl is-active --quiet gateway-plugin || fail "gateway-plugin is not active"
systemctl is-active --quiet gatewayd || fail "gatewayd is not active"
[[ "$(sudo stat -c '%U' "/proc/$(plugin_pid)")" == gateway-plugin ]] || fail "not running as gateway-plugin"
[[ "$(sudo stat -c '%a %U:%G' /etc/gateway-plugin)" == "750 root:gateway-plugin" ]] || fail "/etc/gateway-plugin mode"
[[ "$(sudo stat -c '%a %U:%G' /etc/gateway-plugin/server.json)" == "640 root:gateway-plugin" ]] || fail "server.json mode"
"$plugin_python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' || fail "the release virtualenv is not python 3.12 or newer"

step "the socket is private and only the plugin group reaches it"
[[ "$(sudo stat -c '%a %U:%G' /run/gateway-plugin)" == "750 gateway-plugin:gateway-plugin" ]] || fail "/run/gateway-plugin mode"
[[ "$(sudo stat -c '%a %U:%G' "$socket")" == "660 gateway-plugin:gateway-plugin" ]] || fail "socket mode"
# The user gateway is in neither the owner nor the group class of the socket; its way in is the group gateway-plugin
# (the gatewayd.service drop-in gives the service the same group). runuser (as root, through sudo) can set the group;
# `sudo -g` is refused by the usual `(ALL)` sudoers rule.
rc=0
reach sudo runuser -u gateway -g gateway-plugin -- || rc=$?
[[ "$rc" == 0 ]] || fail "the plugin group cannot reach the socket (status $rc)"
rc=0
reach sudo -u nobody || rc=$?
[[ "$rc" == 3 ]] || fail "an unrelated user was not refused with permission denied (status $rc)"
[[ "$(systemctl show -p SupplementaryGroups --value gatewayd)" == *gateway-plugin* ]] || fail "the gatewayd drop-in has no SupplementaryGroups"
[[ "$(systemctl show -p Wants --value gatewayd)" == *gateway-plugin.service* ]] || fail "the gatewayd drop-in has no Wants="
[[ "$(systemctl show -p After --value gatewayd)" == *gateway-plugin.service* ]] || fail "the gatewayd drop-in has no After="
plugin_gid="$(getent group gateway-plugin | cut -d: -f3)"
gatewayd_groups="$(grep '^Groups:' "/proc/$(gatewayd_pid)/status" | tr -s '[:space:]' ' ')"
[[ " $gatewayd_groups " == *" $plugin_gid "* ]] || fail "the running gatewayd is not in group gateway-plugin"
plugin_groups="$(id -nG gateway-plugin)"
[[ " $plugin_groups " != *" gateway "* ]] || fail "gateway-plugin is in group gateway"

step "the plugin server answers Describe for the group, with both reference plugins"
described="$(sudo runuser -u gateway -g gateway-plugin -- "$plugin_python" -I -c '
import sys

import grpc

from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc

with grpc.insecure_channel("unix:" + sys.argv[1]) as channel:
    info = rpc.PluginServiceStub(channel).Describe(pb.DescribeRequest(), timeout=5)
print(info.protocol_version, ",".join(p.name for p in info.plugins))
' "$socket")" || fail "Describe failed"
[[ "$described" == "gateway.plugin/v1 add-header,tier" ]] || fail "unexpected Describe answer: $described"

step "the plugin user cannot read gateway files, and the unit hides them"
gateway_json=/etc/gateway/gateway.json
sudo test -e "$gateway_json" || fail "the precondition failed: $gateway_json does not exist on the host"
if denied="$(sudo -u gateway-plugin env LC_ALL=C cat "$gateway_json" 2>&1)"; then fail "gateway-plugin read $gateway_json"; fi
[[ "$denied" == *"Permission denied"* ]] || fail "reading $gateway_json failed for another reason than permissions: $denied"
# Inside the unit's own mount namespace the directory is an empty, inaccessible node: even root finds no file there.
if sudo nsenter -t "$(plugin_pid)" -m -- test -e "$gateway_json"; then fail "/etc/gateway is visible inside the unit"; fi
systemd-analyze security gateway-plugin.service --no-pager | tail -3 || true # reported, not asserted: the score is a lab figure

step "a stopped event loop is killed and restarted by the watchdog (WatchdogSec=10)"
before="$(plugin_pid)"
restarts="$(systemctl show -p NRestarts --value gateway-plugin)"
sudo kill -STOP "$before"
wait_restarted "$before" 40 || fail "the stopped server was not restarted within 40 s"
[[ "$(systemctl show -p NRestarts --value gateway-plugin)" -gt "$restarts" ]] || fail "systemd did not count a restart"
sudo journalctl -u gateway-plugin --no-pager -n 20 | grep -i watchdog || echo "note: no watchdog line in the journal (the restart itself was verified)"

step "a bad plugin configuration ends in a failed unit and is repaired by reset-failed"
sudo cp /etc/gateway-plugin/server.json "$work/good.json"
restore_config=1
echo '{' | sudo tee /etc/gateway-plugin/server.json >/dev/null
# ExecStartPre --check fails with exit 78. systemd retries a failed ExecStartPre until the start limit (10 starts in
# 60 s, about 10 s) and then leaves the unit failed; it never becomes active with this file.
sudo systemctl restart gateway-plugin || true
for _ in $(seq 1 40); do
  if systemctl is-failed --quiet gateway-plugin; then
    break
  fi
  sleep 1
done
systemctl is-failed --quiet gateway-plugin || fail "the unit did not end failed with an invalid configuration"
echo "result: $(systemctl show -p Result --value gateway-plugin)"
journal="$(sudo journalctl -u gateway-plugin --no-pager -n 40)"
[[ "$journal" == *configuration_error* ]] || fail "the journal does not name the configuration error"
systemctl is-active --quiet gatewayd || fail "gatewayd stopped with the plugin server"
sudo cp "$work/good.json" /etc/gateway-plugin/server.json
[[ "$(sudo stat -c '%a %U:%G' /etc/gateway-plugin/server.json)" == "640 root:gateway-plugin" ]] || fail "server.json mode changed by the repair"
sudo systemctl reset-failed gateway-plugin
sudo systemctl start gateway-plugin
systemctl is-active --quiet gateway-plugin || fail "not active after the repair"

step "an unusable socket directory exits 78 in the main process and is not restarted (RestartPreventExitStatus=78)"
# This file passes --check (which never touches the socket directory), so the unit starts; the server then finds no
# directory for the socket and exits 78 at once. The unit must go failed without a single automatic restart.
nodir_config='{"socket_path": "/run/gateway-plugin/nodir/x.sock", "plugin_dir": "/opt/zaaf-gracia/current/plugins/python"}'
echo "$nodir_config" | sudo tee /etc/gateway-plugin/server.json >/dev/null
sudo -u gateway-plugin "$plugin_python" -I -m gateway_plugin_server.main --check --config /etc/gateway-plugin/server.json >/dev/null ||
  fail "the precondition failed: --check refuses the configuration with a missing socket directory"
sudo systemctl restart gateway-plugin || true
for _ in $(seq 1 10); do
  if systemctl is-failed --quiet gateway-plugin; then
    break
  fi
  sleep 1
done
systemctl is-failed --quiet gateway-plugin || fail "the unit did not go failed within 10 s with an unusable socket directory"
[[ "$(systemctl show -p ExecMainStatus --value gateway-plugin)" == 78 ]] || fail "the main process did not exit 78"
[[ "$(systemctl show -p NRestarts --value gateway-plugin)" == 0 ]] || fail "systemd restarted a server that exited 78"
journal="$(sudo journalctl -u gateway-plugin --no-pager -n 40)"
[[ "$journal" == *socket_error* ]] || fail "the journal does not name the socket error"
systemctl is-active --quiet gatewayd || fail "gatewayd stopped with the plugin server"
sudo cp "$work/good.json" /etc/gateway-plugin/server.json
sudo systemctl reset-failed gateway-plugin
sudo systemctl start gateway-plugin
systemctl is-active --quiet gateway-plugin || fail "not active after the second repair"
restore_config=0

step "a plugin server crash does not stop gatewayd"
gatewayd_before="$(gatewayd_pid)"
before="$(plugin_pid)"
sudo kill -KILL "$before"
wait_restarted "$before" 20 || fail "the plugin server was not restarted after a crash"
systemctl is-active --quiet gatewayd || fail "gatewayd stopped with the plugin server"
[[ "$(gatewayd_pid)" == "$gatewayd_before" ]] || fail "gatewayd was restarted with the plugin server"

step "uninstall removes the plugin unit and drop-in and leaves what the operator added"
echo '# added by plugin-smoke.sh' | sudo tee "$operator_dropin" >/dev/null
sudo "$release/deploy/vm/uninstall.sh"
[[ ! -e /etc/systemd/system/gateway-plugin.service && ! -e /etc/systemd/system/gatewayd.service.d/python-plugins.conf ]] || fail "unit or drop-in left"
[[ -e "$operator_dropin" ]] || fail "uninstall removed a drop-in it did not install"
sudo rm -f "$operator_dropin"
sudo rmdir /etc/systemd/system/gatewayd.service.d
[[ ! -e /opt/zaaf-gracia ]] || fail "the release tree is left"
getent passwd gateway-plugin >/dev/null || fail "uninstall removed the plugin user"
{ sudo test -f /etc/gateway-plugin/server.json && sudo test -f /etc/gateway/gateway.json; } || fail "uninstall removed configuration"

step "reinstall, then purge removes the plugin configuration, the drop-in of the unit and the user"
sudo "$release/deploy/vm/install.sh" --with-python-plugins --no-start
sudo mkdir -p "$(dirname "$network_dropin")"
echo '# added by plugin-smoke.sh' | sudo tee "$network_dropin" >/dev/null
sudo "$release/deploy/vm/uninstall.sh" --purge
[[ ! -e /etc/gateway-plugin && ! -e "$(dirname "$network_dropin")" ]] || fail "purge left /etc/gateway-plugin or the unit drop-in"
[[ ! -e /etc/gateway && ! -e /var/lib/gateway && ! -e /etc/systemd/system/gatewayd.service.d ]] || fail "purge left gateway data"
if getent passwd gateway-plugin >/dev/null || getent group gateway-plugin >/dev/null; then fail "purge left the plugin user or group"; fi
if getent passwd gateway >/dev/null || getent group gateway >/dev/null; then fail "purge left the gateway user or group"; fi

echo "plugin-smoke: all steps passed for $version"
