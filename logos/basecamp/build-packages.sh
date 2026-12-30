#!/bin/bash
# Build the release packages with Nix and copy them to <out-dir> as
# <module>-<version>-<system>.lgx. Used by install.sh and by CI.
#
#   build-packages.sh <system> <out-dir>
#
# The kindesk_core package also carries the app itself (see build_app.py), so
# people need nothing but Basecamp. Set KINDESK_WITHOUT_APP=1 to leave it out
# when working on KinDesk: the engine then runs from your checkout.
# Needs Python 3.12 with pip (HOST_PYTHON, default python3.12) and frontend/dist.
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

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

build() {
  "$NIX" --extra-experimental-features 'nix-command flakes' build --no-link --print-out-paths "$1"
}

# add_app <package>: put the app next to the plugin, in app/.
add_app() {
  local lgx variant main work="$WORK"
  case "$SYSTEM" in
    x86_64-linux) variant=linux-amd64 main=kindesk_core_plugin.so ;;
    aarch64-linux) variant=linux-arm64 main=kindesk_core_plugin.so ;;
    aarch64-darwin) variant=darwin-arm64 main=kindesk_core_plugin.dylib ;;
    *) echo "unsupported system: $SYSTEM" >&2; return 1 ;;
  esac
  lgx="$(build ".#packages.$SYSTEM.lgx")/bin/lgx"
  mkdir "$work/variant"
  # The root assets stay in the package, so take only the files of this platform.
  tar -xzf "$1" -C "$work/variant" --strip-components 2 "variants/$variant"
  "${HOST_PYTHON:-python3.12}" build_app.py "$SYSTEM" "$work/variant/app"
  "$lgx" add "$1" --variant "$variant" --files "$work/variant" --main "$main" --yes
  "$lgx" verify "$1"
}

for entry in \
  "kindesk_core=.#packages.$SYSTEM.kindesk_core" \
  "kindesk_ui=.#packages.$SYSTEM.kindesk_ui" \
  "loam_core=$LOAM?dir=core#packages.$SYSTEM.lgx-portable" \
  "lan_mesh=$LOAM?dir=lan_mesh#packages.$SYSTEM.lgx-portable"; do
  module="${entry%%=*}"
  echo "building $module ($SYSTEM)"
  out="$(build "${entry#*=}")"
  lgx="$(find "$out" -name '*.lgx' -print -quit)"
  if [[ -z "$lgx" ]]; then
    echo "no .lgx under the $module build" >&2
    exit 1
  fi
  version="$(tar -xzOf "$lgx" manifest.json | python3 -c 'import json, sys; print(json.load(sys.stdin)["version"])')"
  if [[ -z "$version" ]]; then
    echo "no version in the $module manifest" >&2
    exit 1
  fi
  install -m 644 "$lgx" "$DIST/$module-$version-$SYSTEM.lgx"
  if [[ "$module" == kindesk_core && -z "${KINDESK_WITHOUT_APP:-}" ]]; then
    add_app "$DIST/$module-$version-$SYSTEM.lgx"
  fi
done
