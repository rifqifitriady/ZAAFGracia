#!/usr/bin/env bash
# Installs or upgrades ZAAF Gracia from an extracted release tarball.
# Usage: sudo ./deploy/vm/install.sh [--no-start] [--managed]
# Idempotent: re-running with the same release leaves files and `current` as
# they are, but without --no-start it restarts the service (a graceful drain,
# up to about 55 s). A new release is added next to the old ones and `current`
# is switched to it only after `gatewayd check` passes for the new binary.
#
# Managed node (docs/runbooks/managed.md): with --managed, or when
# /etc/systemd/system/gatewayd-managed.service already exists, the installer
# works on the managed unit and leaves the standalone one alone: it does not
# seed or check /etc/gateway/gateway.json, never enables or restarts
# gatewayd.service, refreshes gatewayd-managed.service from the release, and
# restarts it only when it is already enabled (the operator enables it after
# writing /etc/gateway/bootstrap.json). A standalone install is unchanged.
set -euo pipefail

PREFIX=/opt/zaaf-gracia
CONF_DIR=/etc/gateway
CONF_FILE="$CONF_DIR/gateway.json"
STATE_DIR=/var/lib/gateway
UNIT=/etc/systemd/system/gatewayd.service
MANAGED_UNIT=/etc/systemd/system/gatewayd-managed.service
BOOTSTRAP_FILE="$CONF_DIR/bootstrap.json"
SERVICE_USER=gateway

start=1
managed=0
for arg in "$@"; do
  case "$arg" in
    --no-start) start=0 ;;
    --managed) managed=1 ;;
    -h | --help)
      echo "usage: $0 [--no-start] [--managed]"
      exit 0
      ;;
    *)
      echo "unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "install.sh must run as root" >&2
  exit 2
fi

# An existing managed unit means this host is a managed node: an upgrade must not bring the standalone unit back.
if [[ -e "$MANAGED_UNIT" ]]; then
  managed=1
fi

# The tarball root is two levels above this script (deploy/vm/install.sh).
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
binary="$root/bin/gatewayd"
if [[ ! -x "$binary" ]]; then
  echo "no executable bin/gatewayd under $root" >&2
  exit 3
fi
version="$(tr -d '[:space:]' <"$root/VERSION")"
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "VERSION file is missing or malformed" >&2
  exit 3
fi

if ! getent group "$SERVICE_USER" >/dev/null; then
  groupadd --system "$SERVICE_USER"
fi
if ! getent passwd "$SERVICE_USER" >/dev/null; then
  useradd --system --gid "$SERVICE_USER" --home-dir "$STATE_DIR" --no-create-home \
    --shell /usr/sbin/nologin "$SERVICE_USER"
fi

release="$PREFIX/releases/$version"
install -d -m 0755 "$PREFIX" "$PREFIX/releases" "$release"
install -m 0755 "$binary" "$release/gatewayd"
if [[ -d "$root/plugins" ]]; then
  rm -rf "$release/plugins"
  cp -R "$root/plugins" "$release/plugins"
  chmod -R u=rwX,go=rX "$release/plugins"
fi

install -d -m 0750 -o root -g "$SERVICE_USER" "$CONF_DIR"
if [[ $managed -eq 0 && ! -e "$CONF_FILE" ]]; then
  install -m 0640 -o root -g "$SERVICE_USER" "$root/examples/standalone/gateway-minimal.json" "$CONF_FILE"
  echo "seeded $CONF_FILE from examples/standalone/gateway-minimal.json"
fi
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE_DIR"

# Validate the NEW binary against the config, as the service user (the same
# way ExecStartPre does), BEFORE switching `current`. A failed check leaves
# `current` and the running service untouched (set -e stops the script here).
# A managed node is checked against its bootstrap file (when it exists yet);
# there is no gateway.json to check.
if [[ $managed -eq 1 ]]; then
  if [[ -e "$BOOTSTRAP_FILE" ]] && ! runuser -u "$SERVICE_USER" -- "$release/gatewayd" check --managed "$BOOTSTRAP_FILE"; then
    echo "bootstrap check failed for zaaf-gracia $version; 'current' and the running service were not changed" >&2
    exit 1
  fi
elif ! runuser -u "$SERVICE_USER" -- "$release/gatewayd" check --config "$CONF_FILE"; then
  echo "config check failed for zaaf-gracia $version; 'current' and the running service were not changed" >&2
  exit 1
fi

ln -sfn "$release" "$PREFIX/current.new"
mv -T "$PREFIX/current.new" "$PREFIX/current"

if [[ $managed -eq 1 ]]; then
  install -m 0644 "$root/deploy/vm/gatewayd-managed.service" "$MANAGED_UNIT"
  systemctl daemon-reload
  if [[ $start -eq 1 ]]; then
    if systemctl is-enabled --quiet gatewayd-managed.service; then
      # restart (not start) so an upgrade switches to the new binary.
      systemctl restart gatewayd-managed.service
    else
      echo "gatewayd-managed.service is not enabled yet: write $BOOTSTRAP_FILE, then 'systemctl enable --now gatewayd-managed.service'"
    fi
  fi
  echo "installed zaaf-gracia $version (managed node; gatewayd.service untouched)"
  exit 0
fi

install -m 0644 "$root/deploy/vm/gatewayd.service" "$UNIT"
systemctl daemon-reload
systemctl enable gatewayd.service
if [[ $start -eq 1 ]]; then
  # restart (not start) so an upgrade switches to the new binary.
  systemctl restart gatewayd.service
fi
echo "installed zaaf-gracia $version"
