#!/usr/bin/env bash
# Installs or upgrades ZAAF Gracia from an extracted release tarball.
# Usage: sudo ./deploy/vm/install.sh [--no-start]
# Idempotent: re-running with the same release changes nothing; a new release
# is added next to the old ones and `current` is switched to it.
set -euo pipefail

PREFIX=/opt/zaaf-gracia
CONF_DIR=/etc/gateway
CONF_FILE="$CONF_DIR/gateway.json"
STATE_DIR=/var/lib/gateway
UNIT=/etc/systemd/system/gatewayd.service
SERVICE_USER=gateway

start=1
for arg in "$@"; do
  case "$arg" in
    --no-start) start=0 ;;
    -h | --help)
      echo "usage: $0 [--no-start]"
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
ln -sfn "$release" "$PREFIX/current.new"
mv -T "$PREFIX/current.new" "$PREFIX/current"

install -d -m 0750 -o root -g "$SERVICE_USER" "$CONF_DIR"
if [[ ! -e "$CONF_FILE" ]]; then
  install -m 0640 -o root -g "$SERVICE_USER" "$root/examples/standalone/gateway-minimal.json" "$CONF_FILE"
  echo "seeded $CONF_FILE from examples/standalone/gateway-minimal.json"
fi
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE_DIR"

"$PREFIX/current/gatewayd" check --config "$CONF_FILE"

install -m 0644 "$root/deploy/vm/gatewayd.service" "$UNIT"
systemctl daemon-reload
systemctl enable gatewayd.service
if [[ $start -eq 1 ]]; then
  # restart (not start) so an upgrade switches to the new binary.
  systemctl restart gatewayd.service
fi
echo "installed zaaf-gracia $version"
