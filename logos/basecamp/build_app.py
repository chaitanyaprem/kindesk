#!/usr/bin/env python3
"""Assemble the KinDesk app that ships inside the kindesk_core package.

    python3.12 build_app.py <system> <out-dir>

The result holds Python, its libraries, the backend and the built web page.
Nothing is compiled, so any computer can build it for any platform. It must run
with Python 3.12 and pip, because it also writes the bytecode cache. Build the
web page first: ``cd frontend && pnpm install && pnpm build``.
"""
from __future__ import annotations

import compileall
import hashlib
import io
import py_compile
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent

# https://github.com/astral-sh/python-build-standalone (relocatable CPython)
PYTHON_VERSION = "3.12.16"
PYTHON_RELEASE = "20261215"
SYSTEMS = {
    "x86_64-linux": (
        "x86_64-unknown-linux-gnu",
        "482ab7e324d42b0701f9ae88a8a86e9591b84a9a89d69e91d760796474609aad",
        ["manylinux_2_28_x86_64", "manylinux_2_27_x86_64", "manylinux2014_x86_64"],
    ),
    "aarch64-linux": (
        "aarch64-unknown-linux-gnu",
        "377068f63325422b75679c9c1b3f9a73d5630ea545b289cfe4bc6b969dfd1c20",
        ["manylinux_2_28_aarch64", "manylinux_2_27_aarch64", "manylinux2014_aarch64"],
    ),
    "aarch64-darwin": (
        "aarch64-apple-darwin",
        "608715a9847420a9928bdf8d2fb8138b85fdd688880a5f957c25513160597255",
        ["macosx_12_0_arm64"],
    ),
}

# Parts of Python that a server without a window or a compiler never uses.
UNUSED_PYTHON = re.compile(
    r"python/(include|share)/"
    r"|python/lib/(tcl|tk|itcl|thread|pkgconfig|libtcl|libtk|libpython)"
    r"|python/lib/python3\.12/(idlelib|tkinter|turtledemo|ensurepip|pydoc_data|lib2to3"
    r"|config-3\.12|site-packages/.)"
    r"|.*/_tkinter\."
    r"|.*/(tests?|__pycache__)/"
    # Only the interpreter: .lgx files hold no symlinks, so python3 would be a second copy.
    r"|python/bin/(?!python3\.12$)."
)
# "layout" holds PyMuPDF's page-layout models (50 MB); KinDesk never asks for a layout.
UNUSED_LIBRARY = shutil.ignore_patterns(
    "tests", "test", "__pycache__", "mupdf-devel", "test_files", "layout"
)


def fetch_python(system: str, out: Path) -> None:
    triple, sha256, _ = SYSTEMS[system]
    url = (
        "https://github.com/astral-sh/python-build-standalone/releases/download/"
        f"{PYTHON_RELEASE}/cpython-{PYTHON_VERSION}%2B{PYTHON_RELEASE}-{triple}"
        "-install_only_stripped.tar.gz"
    )
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != sha256:
        sys.exit(f"checksum mismatch: {url}")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        wanted = [m for m in archive if not UNUSED_PYTHON.match(m.name)]
        archive.extractall(out, members=wanted, filter="data")


def install_libraries(system: str, site_packages: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install", "--quiet",
                "--disable-pip-version-check", "--no-deps", "--no-compile",
                "--require-hashes", "--only-binary=:all:",
                "--implementation", "cp", "--python-version", "3.12",
                *(f"--platform={name}" for name in SYSTEMS[system][2]),
                "--target", tmp, "-r", str(HERE / "app-requirements.txt"),
            ],
            check=True,
        )
        for entry in Path(tmp).iterdir():
            if entry.name in ("bin", "pymupdf4llm"):
                continue
            if entry.is_dir():
                shutil.copytree(
                    entry, site_packages / entry.name, ignore=UNUSED_LIBRARY
                )
            else:
                shutil.copy2(entry, site_packages / entry.name)


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in SYSTEMS:
        sys.exit(f"usage: build_app.py <{'|'.join(SYSTEMS)}> <out-dir>")
    if sys.version_info[:2] != (3, 12):
        sys.exit("build_app.py needs Python 3.12")
    system, out = sys.argv[1], Path(sys.argv[2])
    dist = REPO / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        sys.exit("frontend/dist is missing: build the web page first")
    out.mkdir(parents=True)  # refuses to reuse a folder

    fetch_python(system, out)
    lib = out / "python" / "lib" / "python3.12"
    (lib / "site-packages").mkdir(exist_ok=True)
    install_libraries(system, lib / "site-packages")
    shutil.copytree(REPO / "backend", out / "backend", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(dist, out / "frontend" / "dist")
    shutil.copy2(REPO / "LICENSE", out / "LICENSE")
    # Update the versions and source links in it together with app-requirements.txt.
    shutil.copytree(HERE / "third_party" / "app", out / "third_party")

    # Basecamp checks that installed files do not change, so Python must not write
    # its cache there. Ship the cache; it is the same on every platform.
    for folder in (lib, out / "backend"):
        if not compileall.compile_dir(
            folder,
            quiet=1,
            workers=0,
            stripdir=str(out),
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        ):
            sys.exit(f"could not compile {folder}")


if __name__ == "__main__":
    main()
