#!/usr/bin/env bash
# Scripted VM test of the Python plugin server next to a managed node (C4 spec sections 5.2 and 12, D9).
# Runs on a disposable Linux host with systemd as PID 1, python3 >= 3.12 with venv, network access for pip and
# passwordless sudo (GitHub ubuntu-24.04 runners). Never run it on a host you care about.
# Usage: deploy/tests/plugin-managed-smoke.sh path/to/zaaf-gracia-X.Y.Z-linux-ARCH.tar.gz
# It starts from a host with no ZAAF Gracia install and refuses to run on one (the last step purges the install). It
# needs no control plane: it checks what the installer and systemd do for a managed node, not the node itself
# (tests/integration/test_python_plugin_managed.py).
# After a failed run the exit trap only stops the plugin server and removes the temporary directory; the units, the
# drop-in, the users, /run/gateway-plugin and the configuration stay. Run `sudo deploy/vm/uninstall.sh --purge` before
# running the script again.
set -eEuo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: $0 path/to/zaaf-gracia-X.Y.Z-linux-ARCH.tar.gz" >&2
  exit 2
fi
# The last step purges the install, so never start on a host that already has one.
for existing in /opt/zaaf-gracia /etc/gateway /etc/gateway-plugin /var/lib/gateway /run/gateway-plugin /etc/systemd/system/gatewayd.service \
  /etc/systemd/system/gatewayd-managed.service /etc/systemd/system/gateway-plugin.service \
  /etc/systemd/system/gateway-plugin.service.d; do
  if [[ -e "$existing" ]]; then
    echo "refusing to run: ZAAF Gracia is already installed on this host ($existing exists)" >&2
    exit 2
  fi
done
# The purge also removes the service users, so an account of that name without any file of ours counts as well.
for account in gateway gateway-plugin; do
  if getent passwd "$account" >/dev/null; then
    echo "refusing to run: the account $account exists on this host" >&2
    exit 2
  fi
done
tarball="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
work="$(mktemp -d)"
cleanup() {
  sudo systemctl stop gateway-plugin 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT
fail() {
  echo "FAIL: $*" >&2
  sudo journalctl -u gateway-plugin --no-pager -n 40 >&2 || true
  exit 1
}
step() { echo "== $*"; }
trap 'fail "unexpected failure at line $LINENO"' ERR

cd /

tar -xzf "$tarball" -C "$work"
release="$(find "$work" -mindepth 1 -maxdepth 1 -type d | head -1)"
version="$(cat "$release/VERSION")"

step "install with --managed --with-python-plugins --no-start"
sudo "$release/deploy/vm/install.sh" --managed --with-python-plugins --no-start
[[ -f /etc/systemd/system/gatewayd-managed.service && -f /etc/systemd/system/gateway-plugin.service ]] || fail "a unit is missing"
[[ -f /etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf ]] || fail "the managed drop-in is missing"
[[ ! -e /etc/systemd/system/gatewayd.service && ! -e /etc/systemd/system/gatewayd.service.d ]] || fail "a standalone unit was installed"
# The installer made the socket directory before the bootstrap check could look for it, with the owner and mode the unit gives it.
[[ "$(sudo stat -c '%a %U:%G' /run/gateway-plugin)" == "750 gateway-plugin:gateway-plugin" ]] || fail "the installer did not create /run/gateway-plugin"
# Only a problem with how systemd reads the files fails the step; warnings about sandbox options a given systemd lacks do not.
verify="$(systemd-analyze verify /etc/systemd/system/gateway-plugin.service /etc/systemd/system/gatewayd-managed.service 2>&1 || true)"
if grep -E -i 'unknown (key|section)|failed to parse|unit .* is not loaded|bad unit file' <<<"$verify"; then
  fail "systemd-analyze verify found a problem in the units"
fi

step "systemd reads the drop-in: the managed node joins the plugin group and starts after the plugin server"
[[ "$(systemctl show -p SupplementaryGroups --value gatewayd-managed)" == *gateway-plugin* ]] || fail "no SupplementaryGroups"
[[ "$(systemctl show -p Wants --value gatewayd-managed)" == *gateway-plugin.service* ]] || fail "no Wants="
[[ "$(systemctl show -p After --value gatewayd-managed)" == *gateway-plugin.service* ]] || fail "no After="
[[ "$(systemctl show -p Requires --value gatewayd-managed)" != *gateway-plugin.service* ]] || fail "Requires= must not name the plugin unit"

step "the socket directory outlives a stop of the plugin server (check --managed needs it as an allowed root)"
sudo systemctl start gateway-plugin
[[ "$(sudo stat -c '%a %U:%G' /run/gateway-plugin)" == "750 gateway-plugin:gateway-plugin" ]] || fail "/run/gateway-plugin mode"
sudo systemctl stop gateway-plugin
[[ -d /run/gateway-plugin ]] || fail "/run/gateway-plugin was removed when the plugin server stopped"
[[ "$(sudo stat -c '%a %U:%G' /run/gateway-plugin)" == "750 gateway-plugin:gateway-plugin" ]] || fail "/run/gateway-plugin changed owner or mode"
sudo systemctl start gateway-plugin
systemctl is-active --quiet gateway-plugin || fail "the plugin server did not start again over the kept directory"

step "uninstall removes the managed drop-in and the kept socket directory"
sudo systemctl stop gateway-plugin
[[ -d /run/gateway-plugin ]] || fail "the kept socket directory is gone before the uninstall"
sudo "$release/deploy/vm/uninstall.sh" --purge
[[ ! -e /etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf ]] || fail "the managed drop-in is left"
[[ ! -e /run/gateway-plugin ]] || fail "the uninstall left /run/gateway-plugin, which a later check --managed would still find"
if getent passwd gateway-plugin >/dev/null; then fail "purge left the plugin user"; fi

echo "plugin-managed-smoke: all steps passed for $version"
