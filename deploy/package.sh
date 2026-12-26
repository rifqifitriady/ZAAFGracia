#!/usr/bin/env bash
# Builds one release tarball from a compiled gatewayd binary.
# Usage: deploy/package.sh VERSION ARCH BINARY OUT_DIR
#   VERSION  e.g. 0.1.0 (must match the workspace version)
#   ARCH     amd64 | arm64
#   BINARY   path to the release gatewayd for ARCH
#   OUT_DIR  where zaaf-gracia-VERSION-linux-ARCH.tar.gz is written
set -euo pipefail

if [[ $# -ne 4 ]]; then
  echo "usage: $0 VERSION ARCH BINARY OUT_DIR" >&2
  exit 2
fi
version="$1" arch="$2" binary="$3" out="$4"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "bad VERSION: $version" >&2; exit 2; }
[[ "$arch" == amd64 || "$arch" == arm64 ]] || { echo "bad ARCH: $arch" >&2; exit 2; }
[[ -x "$binary" ]] || { echo "not an executable: $binary" >&2; exit 2; }

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
name="zaaf-gracia-$version-linux-$arch"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
dir="$stage/$name"
mkdir -p "$dir/bin" "$dir/deploy/vm" "$dir/examples" "$dir/docs"

install -m 0755 "$binary" "$dir/bin/gatewayd"
install -m 0755 "$repo/deploy/vm/install.sh" "$repo/deploy/vm/uninstall.sh" "$dir/deploy/vm/"
install -m 0644 "$repo/deploy/vm/gatewayd.service" "$repo/deploy/vm/gatewayd-managed.service" "$dir/deploy/vm/"
# The optional Python plugin server (C4c): unit, gatewayd drop-in, seed configuration, sources and the runtime lock.
install -m 0644 "$repo/deploy/vm/gateway-plugin.service" "$repo/deploy/vm/plugin-server.json" "$dir/deploy/vm/"
mkdir -p "$dir/deploy/vm/gatewayd.service.d" "$dir/python/plugin-server"
install -m 0644 "$repo/deploy/vm/gatewayd.service.d/python-plugins.conf" "$dir/deploy/vm/gatewayd.service.d/"
mkdir -p "$dir/deploy/vm/gatewayd-managed.service.d"
install -m 0644 "$repo/deploy/vm/gatewayd-managed.service.d/python-plugins.conf" "$dir/deploy/vm/gatewayd-managed.service.d/"
cp -R "$repo/python/plugin-server/src" "$dir/python/plugin-server/src"
find "$dir/python/plugin-server/src" \( -name __pycache__ -o -name '*.egg-info' \) -prune -exec rm -rf {} +
install -m 0644 "$repo/python/plugin-server/pyproject.toml" "$repo/python/plugin-server/README.md" \
  "$repo/python/plugin-server/requirements.lock" "$dir/python/plugin-server/"
cp -R "$repo/examples/standalone" "$dir/examples/standalone"
cp -R "$repo/docs/runbooks" "$dir/docs/runbooks"
[[ -d "$repo/plugins/lua/add-header" ]] || { echo "missing plugins/lua/add-header (V5)" >&2; exit 2; }
mkdir -p "$dir/plugins/lua"
cp -R "$repo/plugins/lua/add-header" "$dir/plugins/lua/add-header"
[[ -d "$repo/plugins/python/add-header" && -d "$repo/plugins/python/tier" ]] || { echo "missing plugins/python (C4c)" >&2; exit 2; }
mkdir -p "$dir/plugins/python"
cp -R "$repo/plugins/python/add-header" "$repo/plugins/python/tier" "$dir/plugins/python/"
find "$dir/plugins/python" -name __pycache__ -prune -exec rm -rf {} +
install -m 0644 "$repo/LICENSE" "$dir/LICENSE"
echo "$version" >"$dir/VERSION"

mkdir -p "$out"
# Reproducible-ish: fixed owner, sorted entries, mtime from the commit.
mtime="${SOURCE_DATE_EPOCH:-$(git -C "$repo" log -1 --format=%ct)}"
# gzip -n keeps the name and time out of the gzip header. Written inside the staging directory and moved only
# when tar succeeded, so a failing tar (bsdtar has no --sort) leaves no partial file in OUT_DIR.
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime="@$mtime" \
  -C "$stage" -cf - "$name" | gzip -n >"$stage/$name.tar.gz"
mv "$stage/$name.tar.gz" "$out/$name.tar.gz"
echo "$out/$name.tar.gz"
