#!/bin/bash
# Build the three Basecamp packages for this machine and install them.
# Host paths are written only into the installed kindesk_core directory.
# This lgpm drops the package-root assets/ tree, and Basecamp refuses to
# open a module whose installed bytes differ from manifest.hashes. The
# steps after install put the icon back and fold host-paths.txt into the
# kindesk_core variant hash.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd ../.. && pwd)"
PY="$ROOT/.venv/bin/python"

case "$(uname -s)" in
  Darwin)
    : "${KINDESK_MODULES_DIR:=$HOME/Library/Application Support/Logos/LogosBasecamp/modules}"
    : "${KINDESK_PLUGINS_DIR:=$HOME/Library/Application Support/Logos/LogosBasecamp/plugins}"
    ;;
  Linux)
    : "${KINDESK_MODULES_DIR:=$HOME/.local/share/Logos/LogosBasecamp/modules}"
    : "${KINDESK_PLUGINS_DIR:=$HOME/.local/share/Logos/LogosBasecamp/plugins}"
    ;;
  *)
    echo "Basecamp packages from this branch install on Linux and macOS. On Windows, run install-windows.ps1." >&2
    exit 1
    ;;
esac

if [[ ! -x "$PY" ]]; then
  echo "missing venv python at .venv/bin/python" >&2
  echo "from the repository root: python3 -m venv .venv && .venv/bin/pip install -e ." >&2
  exit 1
fi
if [[ ! -f "$ROOT/frontend/dist/index.html" ]]; then
  echo "missing frontend/dist/index.html. From frontend/: pnpm install && pnpm build" >&2
  exit 1
fi

NIX="${NIX:-nix}"
if ! command -v "$NIX" >/dev/null 2>&1; then
  NIX=/nix/var/nix/profiles/default/bin/nix
fi
if ! command -v "$NIX" >/dev/null 2>&1; then
  echo "nix is not on PATH" >&2
  exit 1
fi

LGPM="${LGPM:-lgpm}"
if ! command -v "$LGPM" >/dev/null 2>&1; then
  if [[ "$(uname -s)" == "Darwin" && -x /nix/store/vkp6fd44yj2achyqsy1icbwxpmj2srwm-logos-package-manager-cli-1.0.0-dev/bin/lgpm ]]; then
    LGPM=/nix/store/vkp6fd44yj2achyqsy1icbwxpmj2srwm-logos-package-manager-cli-1.0.0-dev/bin/lgpm
  else
    LGPM=""
  fi
fi

DATA_DIR="$(dirname "$KINDESK_MODULES_DIR")"
if [[ ! -d "$DATA_DIR" ]]; then
  echo "Basecamp data directory does not exist: $DATA_DIR" >&2
  echo "Open Logos Basecamp once, or set KINDESK_MODULES_DIR and KINDESK_PLUGINS_DIR." >&2
  exit 1
fi

OUT="${KINDESK_LGX_DIR:-}"
if [[ -z "$OUT" ]]; then
  OUT="$(mktemp -d /tmp/kd-basecamp-lgx-XXXXXX)"
fi
mkdir -p "$OUT"

lgx_of() {
  local link="$1"
  if [[ -f "$link" ]]; then
    echo "$link"
    return
  fi
  # nix --out-link is a symlink. BSD find does not descend into it.
  local root found
  root="$(cd "$link" && pwd -P)"
  found="$(find "$root" -name '*.lgx' -print -quit)"
  if [[ -z "$found" ]]; then
    echo "no .lgx under $link" >&2
    exit 1
  fi
  echo "$found"
}

if [[ "${KINDESK_SKIP_BUILD:-}" != "1" ]]; then
  echo "building kindesk_core"
  "$NIX" build --out-link "$OUT/core" .#kindesk_core
  echo "building kindesk_ui_backend"
  "$NIX" build --out-link "$OUT/backend" .#kindesk_ui_backend
  echo "building kindesk_ui"
  "$NIX" build --out-link "$OUT/ui" .#kindesk_ui
fi

install_one() {
  local file
  file="$(lgx_of "$1")"
  echo "installing $(basename "$file")"
  "$LGPM" install --file "$file" --allow-unsigned \
    --modules-dir "$KINDESK_MODULES_DIR" \
    --ui-plugins-dir "$KINDESK_PLUGINS_DIR"
}

if [[ -n "$LGPM" && "${KINDESK_SKIP_BUILD:-}" != "1" ]]; then
  install_one "$OUT/core"
  install_one "$OUT/backend"
  install_one "$OUT/ui"
elif [[ "${KINDESK_SKIP_BUILD:-}" != "1" ]]; then
  echo "lgpm is not on PATH. Install these three packages from Basecamp: Package Manager, Install Local Package." >&2
  lgx_of "$OUT/core"
  lgx_of "$OUT/backend"
  lgx_of "$OUT/ui"
  echo "Then run this script again with KINDESK_SKIP_BUILD=1 so the icon and host-paths.txt land in the install." >&2
  exit 2
fi

CORE_DIR="$KINDESK_MODULES_DIR/kindesk_core"
if [[ ! -d "$CORE_DIR" ]]; then
  echo "kindesk_core was not installed under the modules directory" >&2
  exit 1
fi
if [[ ! -f "$CORE_DIR/variant" ]]; then
  echo "installed kindesk_core has no variant file" >&2
  exit 1
fi
UI_DIR="$KINDESK_PLUGINS_DIR/kindesk_ui"
# lgpm drops package-root assets/. Basecamp loads plugins/kindesk_ui/assets/icon.png
# and hashes it, so replace that file from the installed icon on every install.
if [[ -f "$UI_DIR/icon.png" ]]; then
  mkdir -p "$UI_DIR/assets"
  cp "$UI_DIR/icon.png" "$UI_DIR/assets/icon.png"
  chmod 644 "$UI_DIR/assets/icon.png"
fi

umask 077
cat > "$CORE_DIR/host-paths.txt" <<EOF
python=$PY
repo_root=$ROOT
EOF
chmod 600 "$CORE_DIR/host-paths.txt"

python3 - "$CORE_DIR/manifest.json" "$CORE_DIR/variant" <<'PY'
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
variant_name = Path(sys.argv[2]).read_text().strip()
if not variant_name or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._+-" for c in variant_name):
    raise SystemExit("variant file is empty or unsafe")
core = manifest_path.parent
files = [
    (path.name, sha(path.read_bytes()))
    for path in sorted(core.iterdir())
    if path.is_file() and path.name not in ("manifest.json", "variant")
]
manifest = json.loads(manifest_path.read_text())
hashes = manifest.setdefault("hashes", {})
hashes["variants/" + variant_name] = leaf(files)
children = {}
for key, digest in hashes.items():
    prefix = "variants/"
    if key.startswith(prefix) and "/" not in key[len(prefix):]:
        children[key[len(prefix):]] = digest
hashes["variants"] = parent(children)
top = {}
for name in ("assets", "variants", "docs", "licenses"):
    if name in hashes:
        top[name] = hashes[name]
hashes["root"] = parent(top)
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
PY

echo "installed kindesk_core, kindesk_ui_backend, and kindesk_ui"
echo "quit Basecamp and open it again before loading the status screen"
