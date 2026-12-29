#!/usr/bin/env python3
"""Install KinDesk .lgx packages into Logos Basecamp without lgpm.

An .lgx is a gzip tarball: manifest.json, an optional package-root assets/
tree, and variants/<platform>/ with the files for each platform. Installing
one means unpacking the variant for this machine into modules/<name>/ (core
modules) or plugins/<name>/ (ui_qml views), next to manifest.json and a
`variant` file naming the platform. That is what `lgpm install` does, except
lgpm drops assets/, and Basecamp then refuses the view because its hashed
assets/icon.png is missing. This keeps it.

The installed package files — including manifest.json — are left byte-for-byte
unmodified. kindesk_core gets a private host-paths.txt outside the hashed
module directory (under the user's config dir by default) naming this checkout
and its venv python, so the core can find and start the engine without
changing the installed module.

Usage:
  lgx_install.py --modules-dir D --plugins-dir D --python P --repo-root R PKG.lgx...
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import stat
import sys
import tarfile
from pathlib import Path, PurePosixPath


# Modules other Basecamp apps use too. A newer copy already installed is kept.
SHARED_MODULES = frozenset({"loam_core", "lan_mesh"})


def version_key(text: str) -> tuple[int, ...]:
    """Numeric part of a dotted version ("0.10.0-rc1" -> (0, 10, 0))."""
    return tuple(int(part) for part in re.match(r"[0-9.]*", text)[0].split(".") if part)


def newer_installed_version(target: Path, version: str) -> str | None:
    """The installed version when it is newer than `version`, otherwise None."""
    try:
        installed = json.loads((target / "manifest.json").read_text(encoding="utf-8"))["version"]
        return installed if version_key(installed) > version_key(version) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def host_variants() -> list[str]:
    """Variant names this machine can load, most specific first."""
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Darwin" and machine in ("arm64", "aarch64"):
        return ["darwin-arm64", "aarch64-darwin"]
    if system == "Linux" and machine in ("x86_64", "amd64"):
        return ["linux-x86_64", "linux-amd64", "x86_64-linux"]
    if system == "Linux" and machine in ("aarch64", "arm64"):
        return ["linux-arm64", "linux-aarch64", "aarch64-linux"]
    raise SystemExit(f"unsupported platform: {system} {machine}")


def default_host_paths_file() -> Path:
    """Private per-user host-paths.txt location outside the module directory."""
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "KinDesk" / "host-paths.txt"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        candidate = Path(xdg)
        if candidate.is_absolute() and ".." not in candidate.parts:
            return candidate / "kindesk" / "host-paths.txt"
    return Path.home() / ".config" / "kindesk" / "host-paths.txt"


def safe_relpath(name: str) -> PurePosixPath:
    path = PurePosixPath(name.removeprefix("./"))
    if path.is_absolute() or ".." in path.parts:
        raise SystemExit(f"refusing unsafe path in package: {name}")
    return path


def read_package(path: Path) -> tuple[dict, dict[PurePosixPath, tuple[bytes, int]]]:
    files: dict[PurePosixPath, tuple[bytes, int]] = {}
    with tarfile.open(path, "r:gz") as tar:
        for member in tar.getmembers():
            if member.isdir():
                continue
            if not member.isfile():
                raise SystemExit(f"{path.name}: unsupported entry {member.name}")
            data = tar.extractfile(member).read()  # type: ignore[union-attr]
            files[safe_relpath(member.name)] = (data, member.mode)
    manifest_entry = files.get(PurePosixPath("manifest.json"))
    if manifest_entry is None:
        raise SystemExit(f"{path.name}: no manifest.json")
    return json.loads(manifest_entry[0]), files


def install_package(path: Path, modules_dir: Path, plugins_dir: Path) -> Path:
    manifest, files = read_package(path)
    name = manifest["name"]
    if not name or "/" in name or name.startswith("."):
        raise SystemExit(f"{path.name}: bad module name {name!r}")
    # ui_qml packages have an empty "main", so read the variants off the files.
    available = sorted({rel.parts[1] for rel in files if len(rel.parts) > 2 and rel.parts[0] == "variants"})
    variant = next((v for v in host_variants() if v in available), None)
    if variant is None:
        raise SystemExit(f"{path.name}: no variant for this machine (package has {available})")

    kind = manifest.get("type", "core")
    target = (plugins_dir if kind == "ui_qml" else modules_dir) / name
    if name in SHARED_MODULES:
        newer = newer_installed_version(target, str(manifest.get("version", "")))
        if newer is not None:
            print(f"kept {name} {newer}, newer than this release's {manifest.get('version')}")
            return target
    staging = target.with_name(f".{name}.installing")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    prefix = PurePosixPath("variants") / variant
    count = 0
    for rel, (data, mode) in files.items():
        if rel.parts[:2] == prefix.parts:
            out = staging / PurePosixPath(*rel.parts[2:])
        elif rel.parts[0] == "assets":
            out = staging / rel
        else:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        os.chmod(out, 0o755 if mode & 0o111 else 0o644)
        count += 1
    (staging / "manifest.json").write_bytes(files[PurePosixPath("manifest.json")][0])
    (staging / "variant").write_text(variant)

    if target.exists():
        shutil.rmtree(target)
    staging.rename(target)
    print(f"installed {name} {manifest.get('version', '?')} ({variant}, {count} files) -> {target}")

    if kind == "ui_qml":
        backend_value = None
        installed_metadata = target / "metadata.json"
        if installed_metadata.is_file():
            try:
                metadata = json.loads(installed_metadata.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                metadata = {}
            if isinstance(metadata, dict) and isinstance(metadata.get("backend"), str):
                backend_value = metadata["backend"]
        if backend_value is None and isinstance(manifest.get("backend"), str):
            backend_value = manifest["backend"]
        backend_name = f"{name}_backend"
        if (
            name == "kindesk_ui"
            and backend_value == backend_name
            and re.fullmatch(r"[a-z0-9_]+", backend_name) is not None
        ):
            legacy_backend_dir = modules_dir / backend_name
            if legacy_backend_dir.is_symlink():
                raise SystemExit(
                    f"refusing to remove symlinked legacy module {legacy_backend_dir}"
                )
            if legacy_backend_dir.exists():
                shutil.rmtree(legacy_backend_dir)
                print(
                    f"removed legacy standalone module {backend_name} "
                    f"(now bundled in {name})"
                )
    return target


def write_host_paths(host_paths_file: Path, python: Path, repo_root: Path) -> None:
    """Atomically write 0600 host-paths.txt inside a private 0700 directory."""
    parent = host_paths_file.parent
    try:
        resolved_parent = parent.resolve()
    except (OSError, RuntimeError) as exc:
        raise SystemExit(f"cannot resolve host-paths.txt directory: {parent}: {exc}") from exc
    forbidden_parents = {Path("/"), Path("/tmp"), Path("/etc"), Path("/var")}
    try:
        forbidden_parents.add(Path.home().resolve())
    except (OSError, RuntimeError):
        pass
    if resolved_parent in forbidden_parents:
        raise SystemExit(
            f"refusing to use {parent} as host-paths.txt directory; choose a private subdirectory"
        )
    if parent.is_symlink():
        raise SystemExit(f"refusing to write through a symlinked directory: {parent}")
    if parent.exists():
        if not parent.is_dir():
            raise SystemExit(f"host-paths.txt parent is not a directory: {parent}")
    else:
        try:
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise SystemExit(f"cannot create host-paths.txt directory: {exc}") from exc

    try:
        dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SystemExit(f"cannot securely open host-paths.txt directory: {exc}") from exc
    try:
        dir_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_st.st_mode):
            raise SystemExit(f"refusing to use a non-directory host-paths.txt parent: {parent}")
        if dir_st.st_uid != os.geteuid():
            raise SystemExit(
                f"host-paths.txt directory must be owned by this user: {parent}"
            )
        os.fchmod(dir_fd, 0o700)

        try:
            file_st = os.stat(host_paths_file.name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            file_st = None
        if file_st is not None:
            if stat.S_ISLNK(file_st.st_mode):
                raise SystemExit(
                    f"refusing to replace a symlinked host-paths.txt: {host_paths_file}"
                )
            if not stat.S_ISREG(file_st.st_mode):
                raise SystemExit(
                    f"refusing to replace a non-regular host-paths.txt: {host_paths_file}"
                )

        fd = -1
        tmp_name = ""
        for _ in range(128):
            candidate = f".{host_paths_file.name}.{os.urandom(8).hex()}.tmp"
            try:
                fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=dir_fd,
                )
            except FileExistsError:
                continue
            tmp_name = candidate
            break
        if fd < 0:
            raise SystemExit("cannot create a temporary host-paths.txt file")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(f"python={python}\nrepo_root={repo_root}\n".encode())
                handle.flush()
                os.fsync(handle.fileno())
                os.fchmod(handle.fileno(), 0o600)
            os.replace(
                tmp_name,
                host_paths_file.name,
                src_dir_fd=dir_fd,
                dst_dir_fd=dir_fd,
            )
            tmp_name = ""
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
    finally:
        os.close(dir_fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--modules-dir", required=True, type=Path)
    parser.add_argument("--plugins-dir", required=True, type=Path)
    parser.add_argument("--python", required=True, type=Path)
    parser.add_argument("--repo-root", required=True, type=Path)
    parser.add_argument("--host-paths-file", type=Path, default=default_host_paths_file())
    parser.add_argument("packages", nargs="+", type=Path)
    args = parser.parse_args()

    installed = {}
    for package in args.packages:
        target = install_package(package, args.modules_dir, args.plugins_dir)
        installed[target.name] = target
    if "kindesk_core" not in installed:
        print("kindesk_core was not among the packages", file=sys.stderr)
        return 1
    write_host_paths(args.host_paths_file, args.python, args.repo_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
