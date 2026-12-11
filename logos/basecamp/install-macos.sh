#!/bin/bash
# Install KinDesk into Logos Basecamp on Apple Silicon.
set -euo pipefail
if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "install-macos.sh runs on macOS. On Linux or WSL run install-linux.sh." >&2
  exit 1
fi
exec "$(cd "$(dirname "$0")" && pwd)/install-host.sh"
