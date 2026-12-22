#!/usr/bin/env bash
# Installs or upgrades ZAAF Gracia from an extracted release tarball.
# Usage: sudo ./deploy/vm/install.sh [--no-start] [--managed] [--with-python-plugins]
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
#
# Python plugin server (docs/runbooks/python-plugins.md): with --with-python-plugins, or when
# /etc/systemd/system/gateway-plugin.service already exists, the installer also creates the user and group
# gateway-plugin, builds a virtualenv for the release from the hash-checked python/plugin-server/requirements.lock
# (needs python3 >= 3.12 with venv, and network access unless PIP_NO_INDEX and PIP_FIND_LINKS point at a
# wheelhouse), seeds /etc/gateway-plugin/server.json, checks the plugins as gateway-plugin before `current` moves,
# installs gateway-plugin.service and the gatewayd.service drop-in, and restarts the plugin server before gatewayd.
# Off by default; not supported together with --managed until the managed profile (C4d).
set -euo pipefail

PREFIX=/opt/zaaf-gracia
CONF_DIR=/etc/gateway
CONF_FILE="$CONF_DIR/gateway.json"
STATE_DIR=/var/lib/gateway
UNIT=/etc/systemd/system/gatewayd.service
MANAGED_UNIT=/etc/systemd/system/gatewayd-managed.service
BOOTSTRAP_FILE="$CONF_DIR/bootstrap.json"
SERVICE_USER=gateway
PLUGIN_USER=gateway-plugin
PLUGIN_CONF_DIR=/etc/gateway-plugin
PLUGIN_CONF_FILE="$PLUGIN_CONF_DIR/server.json"
PLUGIN_UNIT=/etc/systemd/system/gateway-plugin.service
PLUGIN_DROPIN_DIR=/etc/systemd/system/gatewayd.service.d

start=1
managed=0
with_python=0
for arg in "$@"; do
  case "$arg" in
    --no-start) start=0 ;;
    --managed) managed=1 ;;
    --with-python-plugins) with_python=1 ;;
    -h | --help)
      echo "usage: $0 [--no-start] [--managed] [--with-python-plugins]"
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
# An installed plugin server unit means this host runs plugins: an upgrade refreshes it too.
if [[ -e "$PLUGIN_UNIT" ]]; then
  with_python=1
fi
if [[ $managed -eq 1 && $with_python -eq 1 ]]; then
  echo "--with-python-plugins is not supported on a managed node until the managed profile (C4d)" >&2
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

# The Python plugin server: user, virtualenv of this release, configuration. Nothing here moves `current`.
if [[ $with_python -eq 1 ]]; then
  for file in python/plugin-server/requirements.lock python/plugin-server/pyproject.toml deploy/vm/gateway-plugin.service \
    deploy/vm/gatewayd.service.d/python-plugins.conf deploy/vm/plugin-server.json; do
    if [[ ! -e "$root/$file" ]]; then
      echo "this release has no $file; it was not built with the Python plugin server" >&2
      exit 3
    fi
  done
  # ensurepip is a separate package on Debian and Ubuntu (python3-venv), and `import venv` alone does not show it is missing.
  if ! python3 -c 'import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    echo "--with-python-plugins needs python3 >= 3.12 with the venv module (Debian and Ubuntu: apt-get install python3-venv)" >&2
    exit 3
  fi
  if ! getent group "$PLUGIN_USER" >/dev/null; then
    groupadd --system "$PLUGIN_USER"
  fi
  if ! getent passwd "$PLUGIN_USER" >/dev/null; then
    useradd --system --gid "$PLUGIN_USER" --home-dir /nonexistent --no-create-home \
      --shell /usr/sbin/nologin "$PLUGIN_USER"
  fi
  venv="$release/python/venv"
  stamp="$(sha256sum "$root/python/plugin-server/requirements.lock" | cut -d' ' -f1)-$version"
  if [[ "$(cat "$venv/.zaaf-stamp" 2>/dev/null || true)" != "$stamp" ]]; then
    rm -rf "$release/python"
    install -d -m 0755 "$release/python"
    python3 -m venv "$venv"
    "$venv/bin/python" -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: \
      -r "$root/python/plugin-server/requirements.lock"
    # Built from a copy: the build writes build/ and *.egg-info next to the sources.
    source_copy="$(mktemp -d)"
    trap 'rm -rf "$source_copy"' EXIT
    cp -R "$root/python/plugin-server/." "$source_copy/"
    "$venv/bin/python" -m pip install --disable-pip-version-check --no-deps --no-build-isolation "$source_copy"
    rm -rf "$source_copy"
    trap - EXIT
    printf '%s\n' "$stamp" >"$venv/.zaaf-stamp"
    chmod -R u=rwX,go=rX "$release/python"
  fi
  install -d -m 0750 -o root -g "$PLUGIN_USER" "$PLUGIN_CONF_DIR"
  if [[ ! -e "$PLUGIN_CONF_FILE" ]]; then
    install -m 0640 -o root -g "$PLUGIN_USER" "$root/deploy/vm/plugin-server.json" "$PLUGIN_CONF_FILE"
    echo "seeded $PLUGIN_CONF_FILE from deploy/vm/plugin-server.json"
  fi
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

# The same for the plugin server: load the configuration and every plugin of the NEW release as the plugin
# user. `--plugin-dir` points the check at the new release, since `current` still names the old one.
if [[ $with_python -eq 1 ]] &&
  ! runuser -u "$PLUGIN_USER" -- "$release/python/venv/bin/python" -I -m gateway_plugin_server.main --check \
    --config "$PLUGIN_CONF_FILE" --plugin-dir "$release/plugins/python"; then
  echo "plugin server check failed for zaaf-gracia $version; 'current' and the running services were not changed" >&2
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
if [[ $with_python -eq 1 ]]; then
  install -m 0644 "$root/deploy/vm/gateway-plugin.service" "$PLUGIN_UNIT"
  install -d -m 0755 "$PLUGIN_DROPIN_DIR"
  install -m 0644 "$root/deploy/vm/gatewayd.service.d/python-plugins.conf" "$PLUGIN_DROPIN_DIR/python-plugins.conf"
fi
systemctl daemon-reload
if [[ $with_python -eq 1 ]]; then
  systemctl enable gateway-plugin.service
  if [[ $start -eq 1 ]]; then
    # The plugin server first, so gatewayd's handshake finds it (restart: an upgrade switches to the new code).
    systemctl restart gateway-plugin.service
  fi
fi
systemctl enable gatewayd.service
if [[ $start -eq 1 ]]; then
  # restart (not start) so an upgrade switches to the new binary.
  systemctl restart gatewayd.service
fi
echo "installed zaaf-gracia $version"
