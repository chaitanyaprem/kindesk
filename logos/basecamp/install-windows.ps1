# Native Windows Basecamp cannot load the packages on this branch.
# The plugin talks to the engine over a Unix socket and uses POSIX calls.
# Test from WSL with the Linux AppImage, then install-linux.sh.
$ErrorActionPreference = "Stop"

Write-Host @"
This branch does not build a native Windows Basecamp package.

Basecamp itself has a Windows installer, and the module builder can cross-compile
x86_64-windows from Linux. kindesk_core is not part of that build. It uses a
Unix control socket, dirent, posix_spawn, and chmod 0600. install-linux.sh is
the colleague test, and it has to run inside WSL against the Linux AppImage.

1. Install WSL and a Linux distro (Ubuntu is the one the Basecamp docs assume).
2. Inside that distro, download the Linux AppImage from
   https://github.com/logos-co/logos-basecamp/releases/latest
   (logos-basecamp-x86_64.AppImage on a typical PC). Check it with SHA256SUMS.txt.
3. Clone this repository on the Linux filesystem, for example ~/src/kindesk.
   A checkout under /mnt/c makes Nix very slow.
4. From the clone, follow logos/basecamp/README.md, then run:
     logos/basecamp/install-linux.sh
5. Quit the AppImage and open it again before loading the KinDesk tile.

Packages installed inside WSL do not appear in the Windows Basecamp app.
"@

exit 2
