# KinDesk on Logos Basecamp

Colleagues can install the status screen from this branch on Linux and on Apple Silicon. The tile starts and stops a local engine, opens KinDesk in a browser, and runs the synthetic backup buttons. Two Basecamp windows will not sync. Live device sync is Phase 4, and this package does not include it.

The vault for this install is `synthetic-test-vault` under Basecamp's module data. Do not put real patient records in the checkout. The installer writes `host-paths.txt` into the installed module so the plugin can find this clone's Python and source tree. That file stays on the machine that ran the script.

## Before the install

From the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
cd frontend && pnpm install && pnpm build
```

You need Python 3.12 or newer, Node 20 or newer, pnpm, and Nix. Open Logos Basecamp 0.4 once so it creates its data directory. `lgpm` must be on `PATH`, or set `LGPM` to the binary. If `lgpm` is missing, the script still builds the three `.lgx` files and prints their paths. Install those from Package Manager, then run the script again with `KINDESK_SKIP_BUILD=1`.

## Linux and WSL

Use the x86_64 or aarch64 AppImage from the [Basecamp releases](https://github.com/logos-co/logos-basecamp/releases/latest). Inside WSL, run that AppImage. Packages installed in the distro stay in the distro.

Clone the repo on the Linux filesystem (`~/src/kindesk` is a fine place). A checkout under `/mnt/c` makes Nix very slow.

```bash
logos/basecamp/install-linux.sh
```

Quit Basecamp and open it again, then load the KinDesk tile. The browser button runs `xdg-open` from `/usr/bin`, `/usr/local/bin`, or the NixOS system profile. On Ubuntu that binary is in the `xdg-utils` package.

Modules land in `~/.local/share/Logos/LogosBasecamp/`. If your data directory is somewhere else, set `KINDESK_MODULES_DIR` and `KINDESK_PLUGINS_DIR`.

## macOS

Apple Silicon only. Basecamp does not ship an Intel Mac build.

```bash
logos/basecamp/install-macos.sh
```

Quit Basecamp completely and open it again. The tile icon is read at startup.

## Windows

Run `logos/basecamp/install-windows.ps1` from PowerShell. It prints the WSL steps and exits. It does not install into the Windows app.
