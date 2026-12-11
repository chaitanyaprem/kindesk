#!/bin/bash
# Build the three Phase 0-4 packages and install them into Logos Basecamp on Linux.
# Host paths are written only into the installed kindesk_core directory.
# This lgpm drops the package-root assets/ tree, and Basecamp refuses to
# open a module whose installed bytes differ from manifest.hashes. The
# steps after install put the icon back and fold host-paths.txt into the
# kindesk_core variant hash.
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

case "$(uname -m)" in
  x86_64) VARIANT="linux-x86_64" ;;
  aarch64 | arm64) VARIANT="linux-arm64" ;;
  *)
    echo "unsupported architecture: $(uname -m)" >&2
    exit 1
    ;;
esac

NIX="${NIX:-nix}"
if ! command -v "$NIX" >/dev/null 2>&1; then
  NIX=/nix/var/nix/profiles/default/bin/nix
fi
if [[ -z "${LGPM:-}" ]]; then
  if ! command -v lgpm >/dev/null 2>&1; then
    echo "lgpm was not found on PATH." >&2
    echo "Install the Logos package manager CLI, or set LGPM=/absolute/path/to/lgpm." >&2
    exit 1
  fi
  LGPM=lgpm
fi

MODULES="${KINDESK_MODULES_DIR:-$HOME/.local/share/Logos/LogosBasecamp/modules}"
PLUGINS="${KINDESK_PLUGINS_DIR:-$HOME/.local/share/Logos/LogosBasecamp/plugins}"
OUT="$(mktemp -d /tmp/kd-basecamp-lgx-XXXXXX)"
trap 'rm -rf "$OUT"' EXIT

lgx_of() {
  local link="$1"
  if [[ -f "$link" ]]; then
    echo "$link"
    return
  fi
  # nix --out-link is a symlink. Resolve it before searching.
  local root found
  root="$(cd "$link" && pwd -P)"
  found="$(find "$root" -name '*.lgx' -print -quit)"
  if [[ -z "$found" ]]; then
    echo "no .lgx under $link" >&2
    exit 1
  fi
  echo "$found"
}

echo "building kindesk_core ($VARIANT)"
"$NIX" build --out-link "$OUT/core" .#kindesk_core
echo "building kindesk_ui_backend"
"$NIX" build --out-link "$OUT/backend" .#kindesk_ui_backend
echo "building kindesk_ui"
"$NIX" build --out-link "$OUT/ui" .#kindesk_ui

install_one() {
  local file
  file="$(lgx_of "$1")"
  echo "installing $(basename "$file")"
  "$LGPM" install --file "$file" --allow-unsigned \
    --modules-dir "$MODULES" \
    --ui-plugins-dir "$PLUGINS"
}

install_one "$OUT/core"
install_one "$OUT/backend"
install_one "$OUT/ui"

CORE_DIR="$MODULES/kindesk_core"
if [[ ! -d "$CORE_DIR" ]]; then
  echo "kindesk_core was not installed under the modules directory" >&2
  exit 1
fi
UI_DIR="$PLUGINS/kindesk_ui"
# lgpm drops package-root assets/. Basecamp loads plugins/kindesk_ui/assets/icon.png
# and hashes it, so replace that file from the installed icon on every install.
if [[ -f "$UI_DIR/icon.png" ]]; then
  mkdir -p "$UI_DIR/assets"
  cp "$UI_DIR/icon.png" "$UI_DIR/assets/icon.png"
  chmod 644 "$UI_DIR/assets/icon.png"
fi

umask 077
# Written through a private temp file and renamed into place, so a symlink
# planted at host-paths.txt is replaced rather than followed.
HOST_TMP="$(mktemp "$CORE_DIR/.host-paths.XXXXXX")"
cat > "$HOST_TMP" <<EOF
python=$PY
repo_root=$ROOT
EOF
chmod 600 "$HOST_TMP"
mv -f "$HOST_TMP" "$CORE_DIR/host-paths.txt"

python3 - "$CORE_DIR/manifest.json" "$VARIANT" <<'PY'
import hashlib, json, sys
from pathlib import Path

def sha(data):
    return hashlib.sha256(data).hexdigest()

def leaf(files):
    blob = b"".join(
        name.encode() + b"\0" + digest.encode() + b"\n"
        for name, digest in sorted(files)
    )
    return sha(blob)

def parent(children):
    blob = b"".join(
        name.encode() + b"\0" + children[name].encode() + b"\n"
        for name in sorted(children)
    )
    return sha(blob)

manifest_path = Path(sys.argv[1])
variant_name = sys.argv[2]
core = manifest_path.parent
files = [
    (path.name, sha(path.read_bytes()))
    for path in sorted(core.iterdir())
    if path.is_file() and path.name not in ("manifest.json", "variant")
]
variant = leaf(files)
manifest = json.loads(manifest_path.read_text())
manifest["hashes"]["variants/" + variant_name] = variant
manifest["hashes"]["variants"] = parent({variant_name: variant})
manifest["hashes"]["root"] = parent({"variants": manifest["hashes"]["variants"]})
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
PY

echo "installed kindesk_core, kindesk_ui_backend, and kindesk_ui ($VARIANT)"
echo "quit Basecamp and open it again before loading the status screen"
