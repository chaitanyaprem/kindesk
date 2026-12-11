#!/bin/bash
# Install KinDesk into Logos Basecamp on Linux, including WSL.
set -euo pipefail
if [[ "$(uname -s)" != "Linux" ]]; then
  echo "install-linux.sh runs on Linux and inside WSL. On macOS run install-macos.sh." >&2
  exit 1
fi
exec "$(cd "$(dirname "$0")" && pwd)/install-host.sh"
