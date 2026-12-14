#!/usr/bin/env python3
"""Install KinDesk .lgx packages into Logos Basecamp without lgpm.

An .lgx is a gzip tarball: manifest.json, an optional package-root assets/
tree, and variants/<platform>/ with the files for each platform. Installing
one means unpacking the variant for this machine into modules/<name>/ (core
modules) or plugins/<name>/ (ui_qml views), next to manifest.json and a
`variant` file naming the platform. That is what `lgpm install` does, except
lgpm drops assets/, and Basecamp then refuses the view because its hashed
assets/icon.png is missing. This keeps it.

After the three packages are in place, kindesk_core gets host-paths.txt (the
repo checkout and venv python it starts the engine from). Basecamp refuses a
module whose installed files differ from manifest.hashes, so the variant hash
is recomputed to include that file.

Usage:
  lgx_install.py --modules-dir D --plugins-dir D --python P --repo-root R PKG.lgx...
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath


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
    return target


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_hash(children: dict[str, str]) -> str:
    blob = b"".join(
        key.encode() + b"\0" + children[key].encode() + b"\n" for key in sorted(children)
    )
    return sha(blob)


def write_host_paths(core_dir: Path, python: Path, repo_root: Path) -> None:
    host_paths = core_dir / "host-paths.txt"
    old_umask = os.umask(0o077)
    try:
        host_paths.write_text(f"python={python}\nrepo_root={repo_root}\n")
    finally:
        os.umask(old_umask)
    os.chmod(host_paths, 0o600)

    # Same layout the module builder hashes: every top-level file of the
    # installed variant except manifest.json and variant.
    variant = (core_dir / "variant").read_text().strip()
    files = {
        path.name: sha(path.read_bytes())
        for path in sorted(core_dir.iterdir())
        if path.is_file() and path.name not in ("manifest.json", "variant")
    }
    manifest_path = core_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    hashes = manifest["hashes"]
    hashes[f"variants/{variant}"] = tree_hash(files)
    hashes["variants"] = tree_hash(
        {key.split("/", 1)[1]: value for key, value in hashes.items() if key.startswith("variants/")}
    )
    hashes["root"] = tree_hash(
        {key: value for key, value in hashes.items() if key != "root" and "/" not in key}
    )
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--modules-dir", required=True, type=Path)
    parser.add_argument("--plugins-dir", required=True, type=Path)
    parser.add_argument("--python", required=True, type=Path)
    parser.add_argument("--repo-root", required=True, type=Path)
    parser.add_argument("packages", nargs="+", type=Path)
    args = parser.parse_args()

    installed = {}
    for package in args.packages:
        target = install_package(package, args.modules_dir, args.plugins_dir)
        installed[target.name] = target
    core = installed.get("kindesk_core")
    if core is None:
        print("kindesk_core was not among the packages", file=sys.stderr)
        return 1
    write_host_paths(core, args.python, args.repo_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
