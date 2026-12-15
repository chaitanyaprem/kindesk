#!/bin/bash
# Install the two KinDesk packages (kindesk_core and kindesk_ui, which bundles
# kindesk_ui_backend) into Logos Basecamp on macOS (Apple Silicon) or Linux
# (x86_64, arm64).
#
# Where the packages come from, in order:
#   KINDESK_LGX_DIR=<dir>    .lgx files already on disk (a CI artifact, say)
#   KINDESK_RELEASE=<tag>    download them from that GitHub release and check
#                            them against its SHA256SUMS
#   otherwise                build them here with Nix
#
# lgx_install.py unpacks them, so lgpm is not needed. It also writes a private
# host-paths.txt outside the hashed module directory (under the user config
# dir), which is how the core finds this checkout and its venv to start the
# engine without modifying any installed .lgx file.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd ../.. && pwd)"
PY="$ROOT/.venv/bin/python"

if [[ ! -x "$PY" ]]; then
  echo "missing venv python at .venv/bin/python" >&2
  exit 1
fi
if [[ ! -f "$ROOT/frontend/dist/index.html" ]]; then
  echo "missing frontend/dist/index.html. Build the SPA first." >&2
  exit 1
fi

case "$(uname -s)-$(uname -m)" in
  Darwin-arm64) SYSTEM=aarch64-darwin ;;
  Linux-x86_64) SYSTEM=x86_64-linux ;;
  Linux-aarch64 | Linux-arm64) SYSTEM=aarch64-linux ;;
  *)
    echo "unsupported platform: $(uname -s) $(uname -m)" >&2
    exit 1
    ;;
esac

if [[ "$(uname -s)" == Darwin ]]; then
  DATA="$HOME/Library/Application Support/Logos/LogosBasecamp"
else
  DATA="$HOME/.local/share/Logos/LogosBasecamp"
fi
MODULES="${KINDESK_MODULES_DIR:-$DATA/modules}"
PLUGINS="${KINDESK_PLUGINS_DIR:-$DATA/plugins}"
if [[ -z "${KINDESK_MODULES_DIR:-}${KINDESK_PLUGINS_DIR:-}" && ! -d "$DATA" ]]; then
  echo "Basecamp data directory not found at $DATA." >&2
  echo "Open Logos Basecamp once and quit it, or set KINDESK_MODULES_DIR and KINDESK_PLUGINS_DIR." >&2
  exit 1
fi
# A fresh Basecamp creates these only when it installs its first package.
mkdir -p "$MODULES" "$PLUGINS"

OUT="$(mktemp -d /tmp/kd-basecamp-lgx-XXXXXX)"
trap 'rm -rf "$OUT"' EXIT
PACKAGES=()

if [[ -n "${KINDESK_LGX_DIR:-}" ]]; then
  for module in kindesk_core kindesk_ui; do
    found="$(find "$KINDESK_LGX_DIR" -maxdepth 1 -name "$module-*-$SYSTEM.lgx" -print -quit)"
    if [[ -z "$found" ]]; then
      echo "no $module-*-$SYSTEM.lgx in $KINDESK_LGX_DIR" >&2
      exit 1
    fi
    PACKAGES+=("$found")
  done
elif [[ -n "${KINDESK_RELEASE:-}" ]]; then
  REPO="${KINDESK_GITHUB_REPO:-chaitanyaprem/kindesk}"
  BASE="https://github.com/$REPO/releases/download/$KINDESK_RELEASE"
  echo "downloading $SYSTEM packages from $REPO release $KINDESK_RELEASE"
  curl -fsSL -o "$OUT/SHA256SUMS" "$BASE/SHA256SUMS"
  grep -E "  kindesk_[a-z_]+-[^ ]+-$SYSTEM\.lgx$" "$OUT/SHA256SUMS" > "$OUT/wanted" || true
  if [[ "$(wc -l < "$OUT/wanted")" -ne 2 ]]; then
    echo "release $KINDESK_RELEASE does not have the two $SYSTEM packages" >&2
    exit 1
  fi
  while read -r _ file; do
    curl -fsSL -o "$OUT/$file" "$BASE/$file"
    PACKAGES+=("$OUT/$file")
  done < "$OUT/wanted"
  (cd "$OUT" && "$PY" - wanted <<'PY'
import hashlib, sys
for line in open(sys.argv[1]):
    digest, name = line.split()
    if hashlib.sha256(open(name, "rb").read()).hexdigest() != digest:
        sys.exit(f"checksum mismatch: {name}")
print("checksums match SHA256SUMS")
PY
  )
else
  NIX="${NIX:-nix}"
  if ! command -v "$NIX" >/dev/null 2>&1; then
    NIX=/nix/var/nix/profiles/default/bin/nix
  fi
  if [[ ! -x "$(command -v "$NIX")" ]]; then
    echo "Nix not found. Install Nix, or use KINDESK_RELEASE=<tag> to install prebuilt packages." >&2
    exit 1
  fi
  for module in kindesk_core kindesk_ui; do
    echo "building $module ($SYSTEM)"
    "$NIX" build --out-link "$OUT/$module" ".#packages.$SYSTEM.$module"
    # nix --out-link is a symlink, and BSD find does not descend into it.
    found="$(find "$(cd "$OUT/$module" && pwd -P)" -name '*.lgx' -print -quit)"
    if [[ -z "$found" ]]; then
      echo "no .lgx under the $module build" >&2
      exit 1
    fi
    PACKAGES+=("$found")
  done
fi

"$PY" lgx_install.py \
  --modules-dir "$MODULES" \
  --plugins-dir "$PLUGINS" \
  --python "$PY" \
  --repo-root "$ROOT" \
  "${PACKAGES[@]}"

echo "quit Basecamp and open it again before loading the KinDesk screen"
