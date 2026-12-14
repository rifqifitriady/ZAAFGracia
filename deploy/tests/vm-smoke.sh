#!/usr/bin/env bash
# Scripted VM install test (spec §5 "Testing"). Runs on a disposable Linux host
# with systemd as PID 1 and passwordless sudo (GitHub ubuntu-24.04 runners).
# Usage: deploy/tests/vm-smoke.sh path/to/zaaf-gracia-X.Y.Z-linux-ARCH.tar.gz
# It installs, upgrades, rolls back and uninstalls; never run it on a host you care about.
set -eEuo pipefail

tarball="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
fail() { echo "FAIL: $*" >&2; sudo journalctl -u gatewayd --no-pager -n 50 >&2 || true; exit 1; }
step() { echo "== $*"; }
# A failure outside an explicit `|| fail` (for example install.sh itself) dumps the journal too.
trap 'fail "unexpected failure at line $LINENO"' ERR

http_status() { curl -s -o /dev/null -w '%{http_code}' -H 'Host: nomatch.localhost' http://127.0.0.1:8080/; }
main_pid() { systemctl show -p MainPID --value gatewayd; }

tar -xzf "$tarball" -C "$work"
release="$(find "$work" -mindepth 1 -maxdepth 1 -type d | head -1)"
version="$(cat "$release/VERSION")"

step "clean install"
sudo "$release/deploy/vm/install.sh"
systemctl is-active --quiet gatewayd || fail "not active after install"
[[ "$(http_status)" == 404 ]] || fail "unmatched host did not get 404"
[[ "$(ps -o user= -p "$(main_pid)")" == gateway ]] || fail "not running as gateway"
[[ "$(stat -c '%a %U:%G' /etc/gateway)" == "750 root:gateway" ]] || fail "/etc/gateway mode"
[[ "$(sudo stat -c '%a %U:%G' /etc/gateway/gateway.json)" == "640 root:gateway" ]] || fail "config mode"
[[ "$(readlink /opt/zaaf-gracia/current)" == "/opt/zaaf-gracia/releases/$version" ]] || fail "current symlink"

step "admin socket, status, reload and metrics"
gatewayd=/opt/zaaf-gracia/current/gatewayd
socket=/run/gateway/admin.sock
[[ "$(stat -c '%a %U:%G' /run/gateway)" == "750 gateway:gateway" ]] || fail "/run/gateway mode"
[[ "$(sudo stat -c '%a %U:%G' "$socket")" == "660 gateway:gateway" ]] || fail "admin socket mode"
generation() {
  sudo -u gateway "$gatewayd" status --socket "$socket" --output json |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["generation"])'
}
before="$(generation)" || fail "gatewayd status"
pid="$(main_pid)"
sudo systemctl reload gatewayd || fail "systemctl reload"
[[ "$(main_pid)" == "$pid" ]] || fail "reload restarted the process"
[[ "$(generation)" -gt "$before" ]] || fail "reload did not publish a new generation"
curl -fsS -o "$work/metrics" http://127.0.0.1:9090/metrics || fail "metrics endpoint"
grep -q '^gatewayd_' "$work/metrics" || fail "metrics endpoint has no gatewayd_ series"

step "re-install keeps an edited config"
sudo python3 - <<'PY'
import json
p = "/etc/gateway/gateway.json"
d = json.load(open(p))
d["metadata"]["name"] = "edited-by-operator"
json.dump(d, open(p, "w"))
PY
sudo "$release/deploy/vm/install.sh" --no-start
sudo grep -q edited-by-operator /etc/gateway/gateway.json || fail "install overwrote the config"

step "upgrade to a newer release, then roll back"
upgrade="$work/upgrade"
cp -R "$release" "$upgrade"
echo "9.9.9" >"$upgrade/VERSION"
sudo "$upgrade/deploy/vm/install.sh"
[[ "$(readlink /opt/zaaf-gracia/current)" == /opt/zaaf-gracia/releases/9.9.9 ]] || fail "upgrade symlink"
systemctl is-active --quiet gatewayd || fail "not active after upgrade"
sudo ln -sfn "/opt/zaaf-gracia/releases/$version" /opt/zaaf-gracia/current.new
sudo mv -T /opt/zaaf-gracia/current.new /opt/zaaf-gracia/current
sudo systemctl restart gatewayd
systemctl is-active --quiet gatewayd || fail "not active after rollback"
[[ "$(readlink /opt/zaaf-gracia/current)" == "/opt/zaaf-gracia/releases/$version" ]] || fail "rollback symlink"

step "a failing config check leaves current and the running service untouched"
broken="$work/broken"
cp -R "$release" "$broken"
echo "9.9.8" >"$broken/VERSION"
printf '#!/bin/sh\nexit 1\n' >"$broken/bin/gatewayd"
pid="$(main_pid)"
if sudo "$broken/deploy/vm/install.sh"; then fail "install succeeded although the config check failed"; fi
[[ "$(readlink /opt/zaaf-gracia/current)" == "/opt/zaaf-gracia/releases/$version" ]] || fail "a failed check moved current"
systemctl is-active --quiet gatewayd || fail "a failed check stopped the service"
[[ "$(main_pid)" == "$pid" ]] || fail "a failed check restarted the service"
[[ "$(http_status)" == 404 ]] || fail "gateway stopped answering after a failed check"

step "invalid config fails the start (ExecStartPre check)"
sudo cp /etc/gateway/gateway.json "$work/good.json"
echo '{' | sudo tee /etc/gateway/gateway.json >/dev/null
if sudo systemctl restart gatewayd; then fail "started with an invalid config"; fi
sudo cp "$work/good.json" /etc/gateway/gateway.json
sudo systemctl reset-failed gatewayd
sudo systemctl start gatewayd
systemctl is-active --quiet gatewayd || fail "not active after config repair"

step "a rejected reload keeps the running configuration"
before="$(generation)"
sudo cp /etc/gateway/gateway.json "$work/good.json"
echo '{' | sudo tee /etc/gateway/gateway.json >/dev/null
if sudo systemctl reload gatewayd; then fail "reload accepted an invalid config"; fi
sudo cp "$work/good.json" /etc/gateway/gateway.json
[[ "$(generation)" == "$before" ]] || fail "a rejected reload changed the generation"
[[ "$(http_status)" == 404 ]] || fail "gateway stopped answering after a rejected reload"

step "SIGTERM drain takes about 60 s at most (TimeoutStopSec is 75 s)"
start=$(date +%s)
sudo systemctl stop gatewayd
elapsed=$(($(date +%s) - start))
((elapsed <= 65)) || fail "stop took ${elapsed}s (expected 55-60 s)"
[[ "$(systemctl show -p Result --value gatewayd)" == success ]] || fail "stop result"
sudo systemctl start gatewayd

step "uninstall keeps configuration, state and user"
sudo "$release/deploy/vm/uninstall.sh"
[[ ! -e /opt/zaaf-gracia && ! -e /etc/systemd/system/gatewayd.service ]] || fail "binaries or unit left"
{ sudo test -f /etc/gateway/gateway.json && sudo test -d /var/lib/gateway; } || fail "uninstall removed data"
getent passwd gateway >/dev/null || fail "uninstall removed the user"

step "reinstall, then purge"
sudo "$release/deploy/vm/install.sh"
sudo "$release/deploy/vm/uninstall.sh" --purge
[[ ! -e /etc/gateway && ! -e /var/lib/gateway ]] || fail "purge left data"
if getent passwd gateway >/dev/null; then fail "purge left the user"; fi

echo "vm-smoke: all steps passed for $version"
