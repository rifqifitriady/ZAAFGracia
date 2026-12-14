#!/usr/bin/env bash
# Checks that the release notes for a tag are final before anything is built
# or published. Run by `.github/workflows/release.yml`, and by the owner
# before tagging (docs/runbooks/release.md).
# Usage: deploy/check-release-notes.sh vX.Y.Z
# Fails when:
#   - the tag is not vX.Y.Z;
#   - docs/releases/vX.Y.Z.md is missing;
#   - the notes still contain "DRAFT" or "VERIFY AT RELEASE";
#   - the first line of the notes is not "# ZAAF Gracia vX.Y.Z";
#   - the workspace version in Cargo.toml is not X.Y.Z.
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: $0 vX.Y.Z" >&2
  exit 2
fi
tag="$1"
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "bad tag: $tag (expected vX.Y.Z)" >&2; exit 1; }
version="${tag#v}"

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
notes="$repo/docs/releases/$tag.md"
status=0

if [[ ! -f "$notes" ]]; then
  echo "missing docs/releases/$tag.md" >&2
  exit 1
fi

if grep -nE 'DRAFT|VERIFY AT RELEASE' "$notes" >&2; then
  echo "docs/releases/$tag.md is still a draft: remove the lines above" >&2
  status=1
fi

title="$(head -n 1 "$notes")"
if [[ "$title" != "# ZAAF Gracia $tag" ]]; then
  echo "docs/releases/$tag.md starts with '$title', expected '# ZAAF Gracia $tag'" >&2
  status=1
fi

workspace="$(sed -n '/^\[workspace\.package\]/,/^\[/{s/^version = "\(.*\)"/\1/p;}' "$repo/Cargo.toml")"
if [[ "$workspace" != "$version" ]]; then
  echo "Cargo.toml workspace version is '$workspace', tag $tag needs '$version'" >&2
  status=1
fi

if [[ $status -eq 0 ]]; then
  echo "release notes for $tag are final; Cargo.toml version is $version"
fi
exit "$status"
