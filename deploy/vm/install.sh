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
# Off by default. With --managed it installs the same plugin unit and a drop-in for gatewayd-managed.service instead of
# the one for gatewayd.service; the operator then adds /run/gateway-plugin to files.allowed_roots in the bootstrap file,
# because a snapshot may only name a plugin socket inside an allowed root (docs/runbooks/python-plugins.md, section 8);
# the installer creates /run/gateway-plugin itself so that `check --managed` finds that root before the unit has run.
# The virtualenv is stamped with the lock, the server sources and the python3 major.minor. The release that
# `current` names is never rebuilt in place (the running plugin server would lose its interpreter): a changed lock,
# changed sources, another python3 or a changed plugin tree for that release is refused with exit 4; bump VERSION
# or remove the release directory first. python3 must be usable by gateway-plugin: the installer refuses an
# interpreter under /root, /home or /run/user (the unit has ProtectHome=yes) and runs it once as gateway-plugin
# through runuser. An existing gateway-plugin user that is in group gateway is refused (exit 3).
# Exit codes: 1 a check failed or a service failed to restart, 2 usage, 3 environment or tarball, 4 running release.
set -euo pipefail

PREFIX=/opt/zaaf-gracia
CONF_DIR=/etc/gateway
CONF_FILE="$CONF_DIR/gateway.json"
STATE_DIR=/var/lib/gateway
UNIT=/etc/systemd/system/gatewayd.service
MANAGED_UNIT=/etc/systemd/system/gatewayd-managed.service
MANAGED_DROPIN_DIR=/etc/systemd/system/gatewayd-managed.service.d
BOOTSTRAP_FILE="$CONF_DIR/bootstrap.json"
SERVICE_USER=gateway
PLUGIN_USER=gateway-plugin
PLUGIN_CONF_DIR=/etc/gateway-plugin
PLUGIN_CONF_FILE="$PLUGIN_CONF_DIR/server.json"
PLUGIN_UNIT=/etc/systemd/system/gateway-plugin.service
PLUGIN_DROPIN_DIR=/etc/systemd/system/gatewayd.service.d
PLUGIN_RUNTIME_DIR=/run/gateway-plugin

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

release="$PREFIX/releases/$version"

# Python plugin server prerequisites: everything that can refuse runs here, before anything is touched.
if [[ $with_python -eq 1 ]]; then
  # A managed node gets its drop-in on gatewayd-managed.service, a standalone one on gatewayd.service.
  if [[ $managed -eq 1 ]]; then
    dropin_source=deploy/vm/gatewayd-managed.service.d/python-plugins.conf
  else
    dropin_source=deploy/vm/gatewayd.service.d/python-plugins.conf
  fi
  for file in python/plugin-server/requirements.lock python/plugin-server/pyproject.toml python/plugin-server/src \
    deploy/vm/gateway-plugin.service "$dropin_source" deploy/vm/plugin-server.json; do
    if [[ ! -e "$root/$file" ]]; then
      echo "this release has no $file; it was not built with the Python plugin server" >&2
      exit 3
    fi
  done
  # ensurepip is a separate package on Debian and Ubuntu (python3-venv), and `import venv` alone does not show it is missing.
  if ! python3 -c 'import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3, 12) else 1)' >/dev/null 2>&1; then
    echo "--with-python-plugins needs python3 >= 3.12 with the venv module (Debian and Ubuntu: apt-get install python3-venv)" >&2
    exit 3
  fi
  py_path="$(command -v python3)"
  py_real="$(readlink -f "$py_path" 2>/dev/null || printf '%s' "$py_path")"
  case "$py_real" in
    /root/* | /home/* | /run/user/*)
      echo "python3 ($py_real) is under a home directory that gateway-plugin.service cannot read; install a system python3" >&2
      exit 3
      ;;
    *) ;;
  esac
  if getent passwd "$PLUGIN_USER" >/dev/null && [[ " $(id -nG "$PLUGIN_USER") " == *" $SERVICE_USER "* ]]; then
    echo "$PLUGIN_USER must not be in group $SERVICE_USER (it could read the gateway configuration and key); remove it from the group first" >&2
    exit 3
  fi
  py_tag="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  # The stamp: the lock, the server sources and metadata, the interpreter and the release.
  source_hash="$(cd "$root/python/plugin-server" && find src pyproject.toml -type f ! -path '*/__pycache__/*' -exec sha256sum {} + | LC_ALL=C sort | sha256sum | cut -d' ' -f1)"
  lock_hash="$(sha256sum "$root/python/plugin-server/requirements.lock" | cut -d' ' -f1)"
  stamp="$lock_hash-$source_hash-py$py_tag-$version"
  venv="$release/python/venv"
fi

# The running release is never changed in place. A tree that would have to be replaced while `current` names this
# release is refused before anything is touched.
if [[ "$PREFIX/current" -ef "$release" ]]; then
  rebuild=""
  if [[ -d "$root/plugins" && -d "$release/plugins" ]] && ! diff -rq -x __pycache__ "$root/plugins" "$release/plugins" >/dev/null 2>&1; then
    rebuild="the plugins"
  fi
  if [[ $with_python -eq 1 && -d "$release/python" && "$(cat "$venv/.zaaf-stamp" 2>/dev/null || true)" != "$stamp" ]]; then
    rebuild="${rebuild:+$rebuild and }the Python virtualenv"
  fi
  if [[ -n "$rebuild" ]]; then
    echo "zaaf-gracia $version is the running release and $rebuild would have to be replaced; bump VERSION, or remove $release first. Nothing was changed" >&2
    exit 4
  fi
fi

if ! getent group "$SERVICE_USER" >/dev/null; then
  groupadd --system "$SERVICE_USER"
fi
if ! getent passwd "$SERVICE_USER" >/dev/null; then
  useradd --system --gid "$SERVICE_USER" --home-dir "$STATE_DIR" --no-create-home \
    --shell /usr/sbin/nologin "$SERVICE_USER"
fi

install -d -m 0755 "$PREFIX" "$PREFIX/releases" "$release"
install -m 0755 "$binary" "$release/gatewayd"
if [[ -d "$root/plugins" ]]; then
  # An unchanged tree is left alone (the guard above has refused a changed one for the running release).
  if ! diff -rq -x __pycache__ "$root/plugins" "$release/plugins" >/dev/null 2>&1; then
    rm -rf "$release/plugins"
    cp -R "$root/plugins" "$release/plugins"
  fi
  chmod -R u=rwX,go=rX "$release/plugins"
fi

# The Python plugin server: user, virtualenv of this release, configuration. Nothing here moves `current`.
if [[ $with_python -eq 1 ]]; then
  if ! getent group "$PLUGIN_USER" >/dev/null; then
    groupadd --system "$PLUGIN_USER"
  fi
  if ! getent passwd "$PLUGIN_USER" >/dev/null; then
    useradd --system --gid "$PLUGIN_USER" --home-dir /nonexistent --no-create-home \
      --shell /usr/sbin/nologin "$PLUGIN_USER"
  fi
  if ! runuser -u "$PLUGIN_USER" -- "$py_real" -c 'import sys' >/dev/null 2>&1; then
    echo "python3 ($py_real) cannot run as $PLUGIN_USER; install a system python3 that every user can execute" >&2
    exit 3
  fi
  if [[ "$(cat "$venv/.zaaf-stamp" 2>/dev/null || true)" != "$stamp" ]]; then
    rm -rf "$release/python"
    install -d -m 0755 "$release/python"
    python3 -m venv "$venv"
    "$venv/bin/python" -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: \
      -r "$root/python/plugin-server/requirements.lock"
    # Built from a copy: the build writes build/ and *.egg-info next to the sources. --no-index: the project
    # itself is never fetched from an index.
    source_copy="$(mktemp -d)"
    trap 'rm -rf "$source_copy"' EXIT
    cp -R "$root/python/plugin-server/." "$source_copy/"
    "$venv/bin/python" -m pip install --disable-pip-version-check --no-deps --no-build-isolation --no-index "$source_copy"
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
  if [[ $managed -eq 1 ]]; then
    # The bootstrap file may list this directory as an allowed root already, and `check --managed` below refuses a
    # root that does not exist. The unit creates it when it starts and keeps it (RuntimeDirectoryPreserve=yes); until
    # then, on a first install, after an uninstall or with --no-start, it is created here with the same owner and mode.
    install -d -m 0750 -o "$PLUGIN_USER" -g "$PLUGIN_USER" "$PLUGIN_RUNTIME_DIR"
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
  if [[ $with_python -eq 1 ]]; then
    install -m 0644 "$root/deploy/vm/gateway-plugin.service" "$PLUGIN_UNIT"
    install -d -m 0755 "$MANAGED_DROPIN_DIR"
    install -m 0644 "$root/$dropin_source" "$MANAGED_DROPIN_DIR/python-plugins.conf"
  fi
  systemctl daemon-reload
  # As for a standalone node, a service that fails to restart is reported and the next one is still restarted.
  failed=0
  plugin_failed=0
  if [[ $with_python -eq 1 ]]; then
    # `current` has moved: a failure here is reported and the rest still runs, as for the restarts below.
    if ! systemctl enable gateway-plugin.service; then
      echo "gateway-plugin.service could not be enabled and will not start at boot; see: journalctl -xe, then run: systemctl enable gateway-plugin.service" >&2
      failed=1
    fi
    if [[ $start -eq 1 ]]; then
      # The plugin server first, so the node's handshake finds it (restart: an upgrade switches to the new code).
      if ! systemctl restart gateway-plugin.service; then
        echo "gateway-plugin.service failed to restart; see: journalctl -u gateway-plugin.service" >&2
        failed=1
        plugin_failed=1
      fi
    fi
  fi
  if [[ $start -eq 1 ]]; then
    if systemctl is-enabled --quiet gatewayd-managed.service; then
      # restart (not start) so an upgrade switches to the new binary.
      if ! systemctl restart gatewayd-managed.service; then
        echo "gatewayd-managed.service failed to restart; see: journalctl -u gatewayd-managed.service" >&2
        failed=1
      fi
    else
      echo "gatewayd-managed.service is not enabled yet: write $BOOTSTRAP_FILE, then 'systemctl enable --now gatewayd-managed.service'"
    fi
  fi
  # The allowed-root hint is withheld only when the bootstrap file lists exactly this directory as an entry (a longer
  # path that merely starts with it does not count). The restart reminder does not depend on it: a node that was not
  # restarted here (--no-start) keeps its old groups however the bootstrap file reads.
  root_listed=0
  if [[ $with_python -eq 1 && -e "$BOOTSTRAP_FILE" ]] && grep -Eq "\"$PLUGIN_RUNTIME_DIR/?\"" "$BOOTSTRAP_FILE"; then
    root_listed=1
  fi
  if [[ $with_python -eq 1 && $root_listed -eq 0 ]]; then
    echo "plugin server installed: add $PLUGIN_RUNTIME_DIR to files.allowed_roots in $BOOTSTRAP_FILE, or a snapshot that names its socket is refused with PATH_NOT_ALLOWED"
  fi
  if [[ $with_python -eq 1 && ( $root_listed -eq 0 || $start -eq 0 ) ]]; then
    echo "a node that is already running takes the plugin group and the new entry only after: systemctl restart gatewayd-managed"
  fi
  if [[ $failed -eq 1 ]]; then
    echo "installed zaaf-gracia $version, but a service failed to restart" >&2
    if [[ $plugin_failed -eq 1 ]]; then
      echo "the node may have restarted without the plugin server and be unable to apply its cached snapshot; once gateway-plugin.service runs, apply it with: systemctl reload gatewayd-managed" >&2
    fi
    exit 1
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
# A service that fails to restart is reported, and the next one is still restarted: `current` has moved, so a
# plugin server failure must not leave gatewayd on the old binary (it fails closed on its own, spec 5.1).
failed=0
if [[ $with_python -eq 1 ]]; then
  if ! systemctl enable gateway-plugin.service; then
    echo "gateway-plugin.service could not be enabled and will not start at boot; see: journalctl -xe, then run: systemctl enable gateway-plugin.service" >&2
    failed=1
  fi
  if [[ $start -eq 1 ]]; then
    # The plugin server first, so gatewayd's handshake finds it (restart: an upgrade switches to the new code).
    if ! systemctl restart gateway-plugin.service; then
      echo "gateway-plugin.service failed to restart; see: journalctl -u gateway-plugin.service" >&2
      failed=1
    fi
  fi
fi
systemctl enable gatewayd.service
if [[ $start -eq 1 ]]; then
  # restart (not start) so an upgrade switches to the new binary.
  if ! systemctl restart gatewayd.service; then
    echo "gatewayd.service failed to restart; see: journalctl -u gatewayd.service" >&2
    failed=1
  fi
fi
if [[ $failed -eq 1 ]]; then
  echo "installed zaaf-gracia $version, but a service failed to restart" >&2
  exit 1
fi
echo "installed zaaf-gracia $version"
