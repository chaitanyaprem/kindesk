#!/bin/bash
# Build the release packages with Nix and copy them to <out-dir> as
# <module>-<version>-<system>.lgx. Used by install.sh and by CI.
#
#   build-packages.sh <system> <out-dir>
#
# loam_core and lan_mesh (sync over the local network) come from the
# loam-basecamp commit that flake.nix pins as loam_core_src, so the packages
# always match the interface kindesk_core was built against.
set -euo pipefail

SYSTEM="$1"
mkdir -p "$2"
DIST="$(cd "$2" && pwd)"
cd "$(dirname "$0")"

NIX="${NIX:-nix}"
LOAM="$(sed -nE 's|.*url = "(github:[^/]+/loam-basecamp/[0-9a-f]{40})";.*|\1|p' flake.nix)"
if [[ -z "$LOAM" || "$LOAM" == *$'\n'* ]]; then
  echo "flake.nix must pin exactly one loam-basecamp commit" >&2
  exit 1
fi

for entry in \
  "kindesk_core=.#packages.$SYSTEM.kindesk_core" \
  "kindesk_ui=.#packages.$SYSTEM.kindesk_ui" \
  "loam_core=$LOAM?dir=core#packages.$SYSTEM.lgx-portable" \
  "lan_mesh=$LOAM?dir=lan_mesh#packages.$SYSTEM.lgx-portable"; do
  module="${entry%%=*}"
  echo "building $module ($SYSTEM)"
  out="$("$NIX" --extra-experimental-features 'nix-command flakes' build --no-link --print-out-paths "${entry#*=}")"
  lgx="$(find "$out" -name '*.lgx' -print -quit)"
  if [[ -z "$lgx" ]]; then
    echo "no .lgx under the $module build" >&2
    exit 1
  fi
  version="$(tar -xzOf "$lgx" manifest.json | sed -nE 's/^ *"version": *"([^"]+)".*/\1/p')"
  if [[ -z "$version" ]]; then
    echo "no version in the $module manifest" >&2
    exit 1
  fi
  install -m 644 "$lgx" "$DIST/$module-$version-$SYSTEM.lgx"
done
