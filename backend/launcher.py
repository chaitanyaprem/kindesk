"""Dual-server launcher: browser TCP listener + 0600 UDS control app, one lifespan.

Stock uvicorn binds one socket per process, so the Logos engine entry point runs two
``uvicorn.Server`` instances against a single :func:`backend.main.engine_lifespan`:
the browser app on ``127.0.0.1`` (under Logos) and the PHI-free control app on a
unix socket no other user can open (docs/logos/logos-architecture-proposal.md §2, §5).

Hardening invariants implemented here:

* one engine per vault — an exclusive ``flock`` on ``<data_dir>/engine.lock``;
* both listeners are bound **before** ``engine_lifespan`` touches the database, so a
  busy port or a taken socket path aborts before any vault mutation;
* the UDS is created by us under ``umask 0o177`` and chmodded ``0600`` before it ever
  accepts a connection — uvicorn's own unix-socket path would chmod it ``0666``;
* a live control socket is never unlinked (only a provably stale one is);
* shutdown is bounded: SSE subscribers are woken, uvicorn gets a 5 s graceful
  timeout, and a second signal escalates to ``force_exit``.
"""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import fcntl
import logging
import os
import signal
import socket
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

import uvicorn

from .config import Settings
from .control import create_control_app, validate_control_token
from .main import _validate_auth_settings, build_runtime, create_app, engine_lifespan

_LOGGER = logging.getLogger("kindesk.launcher")
_SUPERVISE_POLL_SECONDS = 0.05
_LISTEN_BACKLOG = 128
_SOCKET_PROBE_TIMEOUT_SECONDS = 0.5
_GRACEFUL_SHUTDOWN_SECONDS = 5
_PR_SET_PDEATHSIG = 1
# sockaddr_un.sun_path holds 108 bytes on Linux and 104 on macOS, NUL terminator
# included. Staying under both lets a path validated here bind on either platform.
MAX_UDS_PATH_BYTES = 103

_LOCK_CONFLICT_ERRNOS = frozenset({errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES})


# ---------------------------------------------------------------------------
# Single-instance vault lock
# ---------------------------------------------------------------------------


def acquire_vault_lock(data_dir: Path) -> int:
    """Create ``<data_dir>`` when missing and take an exclusive non-blocking lock.

    The descriptor is returned open and must stay open for the lifetime of the
    engine: ``flock`` is tied to the open file description, so closing (or the
    process exiting) releases it. The lock file itself is never unlinked — removing
    it would let a second instance lock a different inode.
    """
    path = Path(data_dir)
    try:
        path.mkdir(parents=True, mode=0o700)
    except FileExistsError:
        pass
    else:
        # Only a directory we just created is ours to chmod.
        os.chmod(path, 0o700)

    fd = os.open(path / "engine.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if isinstance(exc, BlockingIOError) or exc.errno in _LOCK_CONFLICT_ERRNOS:
            raise RuntimeError(
                "Another KinDesk engine instance already holds the vault lock"
            ) from exc
        raise
    return fd


def _release_vault_lock(fd: int) -> None:
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)


# ---------------------------------------------------------------------------
# UDS path handling
# ---------------------------------------------------------------------------


def _prepare_uds_parent(parent: Path) -> None:
    """Create or validate the socket's parent directory.

    A directory we create is ``0700``. A directory that already exists is never
    chmodded — it is only accepted when it is a real directory we own that no group
    or other user can enter.
    """
    try:
        st = parent.lstat()
    except FileNotFoundError:
        missing: list[Path] = []
        probe = parent
        while True:
            try:
                probe.lstat()
                break
            except FileNotFoundError:
                missing.append(probe)
                if probe.parent == probe:
                    break
                probe = probe.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
            os.chmod(directory, 0o700)
        return

    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"Refusing to use symlinked control socket directory {parent}")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"Refusing to use non-directory control socket parent {parent}")
    if st.st_uid != os.geteuid():
        raise RuntimeError(
            f"Refusing to use control socket directory {parent} owned by uid {st.st_uid}"
        )
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise RuntimeError(
            f"Refusing to use group/world-accessible control socket directory {parent} "
            f"(mode {stat.S_IMODE(st.st_mode):04o}); it must be 0700 and owned by this user."
        )


def _assert_socket_is_stale(uds_path: Path) -> None:
    """Refuse to unlink a control socket that another engine is still serving."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(_SOCKET_PROBE_TIMEOUT_SECONDS)
        probe.connect(str(uds_path))
    except (ConnectionRefusedError, FileNotFoundError):
        return  # nobody is listening — the socket really is stale
    except OSError as exc:
        raise RuntimeError(
            f"Refusing to remove control socket at {uds_path}: liveness probe failed ({exc})."
        ) from exc
    else:
        raise RuntimeError(
            f"Control socket at {uds_path} is already active — refusing to unlink a live "
            "engine's socket."
        )
    finally:
        probe.close()


def prepare_uds_path(uds_path: Path) -> Path:
    """Validate the socket path, create its 0700 parent and clear a stale socket.

    Refuses to delete anything that is not a socket, so a mis-set
    ``KINDESK_UDS_PATH`` can never destroy a file or directory, and refuses to
    delete a socket another engine is actively listening on. Raises ``ValueError``
    before touching the filesystem when the path is relative or cannot fit in
    ``sun_path``.
    """
    uds_path = Path(uds_path)
    if not uds_path.is_absolute():
        raise ValueError(
            f"AF_UNIX path must be absolute, got {uds_path!r}. Set KINDESK_UDS_PATH to an "
            "absolute path."
        )
    encoded = os.fsencode(uds_path)
    if len(encoded) > MAX_UDS_PATH_BYTES:
        raise ValueError(
            f"AF_UNIX path too long: {uds_path} is {len(encoded)} bytes, the limit is "
            f"{MAX_UDS_PATH_BYTES} (sun_path is 108 bytes on Linux, 104 on macOS). "
            "Set KINDESK_UDS_PATH to a shorter path."
        )
    _prepare_uds_parent(uds_path.parent)
    try:
        mode = uds_path.lstat().st_mode
    except FileNotFoundError:
        return uds_path
    if not stat.S_ISSOCK(mode):
        raise RuntimeError(f"Refusing to remove non-socket path at {uds_path}")
    _assert_socket_is_stale(uds_path)
    _LOGGER.warning("removing stale control socket at %s", uds_path)
    uds_path.unlink()
    return uds_path


def bind_uds_socket(uds_path: Path) -> tuple[socket.socket, tuple[int, int]]:
    """Bind and listen on ``uds_path`` at mode 0600, returning the socket and its inode.

    uvicorn's own unix-socket path chmods a fresh socket to ``0666``; binding it here
    under ``umask 0o177`` means the path is ``0600`` from the instant it exists.
    """
    uds_path = Path(uds_path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o177)
    try:
        try:
            sock.bind(str(uds_path))
        except BaseException:
            sock.close()
            raise
        try:
            os.chmod(uds_path, 0o600)
            sock.listen(_LISTEN_BACKLOG)
        except BaseException:
            sock.close()
            with contextlib.suppress(OSError):
                uds_path.unlink()
            raise
    finally:
        os.umask(old_umask)
    st = uds_path.lstat()
    return sock, (st.st_dev, st.st_ino)


def bind_tcp_socket(host: str, port: int) -> socket.socket:
    """Bind and listen on the browser TCP address before the engine starts up."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(_LISTEN_BACKLOG)
    except BaseException:
        sock.close()
        raise
    return sock


def cleanup_uds_path(uds_path: Path, expected_id: tuple[int, int] | None = None) -> None:
    """Unlink ``uds_path`` only when it still is the socket we created.

    ``expected_id`` is the ``(st_dev, st_ino)`` recorded right after binding; when
    it is given, a socket that has since been replaced by another instance is left
    alone.
    """
    path = Path(uds_path)
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        return
    if expected_id is not None and (st.st_dev, st.st_ino) != tuple(expected_id):
        _LOGGER.warning(
            "control socket at %s was replaced by another instance — leaving it alone", path
        )
        return
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


# ---------------------------------------------------------------------------
# Parent-death guard
# ---------------------------------------------------------------------------


def _arm_parent_death_guard() -> int:
    """Ask the kernel to SIGTERM us when our parent dies; return the initial ppid.

    ``PR_SET_PDEATHSIG`` is Linux-only, so the ppid recorded here is also polled by
    :func:`_supervise` — that covers macOS and the window between fork and prctl.
    """
    initial_ppid = os.getppid()
    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.prctl.argtypes = [
                ctypes.c_int,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
            ]
            libc.prctl.restype = ctypes.c_int
            libc.prctl(_PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0)
        except OSError as exc:  # pragma: no cover - libc always present on Linux
            _LOGGER.warning("could not arm PR_SET_PDEATHSIG: %s", exc)
    if os.getppid() != initial_ppid:
        raise RuntimeError("Parent process exited before the engine could start")
    return initial_ppid


# ---------------------------------------------------------------------------
# Servers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _noop_capture_signals() -> Iterator[None]:
    """Stand-in for uvicorn's signal capture — the launcher owns SIGTERM/SIGINT."""
    yield


def _make_server(app, **kwargs) -> uvicorn.Server:
    # access_log=False keeps one-time handoff tokens (query strings) out of the logs.
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            access_log=False,
            timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_SECONDS,
            **kwargs,
        )
    )
    server.install_signal_handlers = lambda: None  # uvicorn < 0.29 API
    server.capture_signals = _noop_capture_signals  # uvicorn >= 0.29 API
    return server


async def _serve_guarded(server: uvicorn.Server, sockets: list[socket.socket], label: str) -> None:
    """Run one uvicorn server, turning its ``sys.exit`` into a clean ``RuntimeError``."""
    try:
        await server.serve(sockets=sockets)
    except SystemExit as exc:
        raise RuntimeError(
            f"uvicorn {label} server exited during startup (exit code {exc.code})"
        ) from exc


async def _supervise(
    tcp_server: uvicorn.Server,
    uds_server: uvicorn.Server,
    tcp_sock: socket.socket,
    uds_sock: socket.socket,
    ready_event: asyncio.Event | None,
    request_shutdown,
    parent_pid: int | None = None,
) -> None:
    tasks = [
        asyncio.create_task(
            _serve_guarded(tcp_server, [tcp_sock], "browser"), name="kindesk-browser-server"
        ),
        asyncio.create_task(
            _serve_guarded(uds_server, [uds_sock], "control"), name="kindesk-control-server"
        ),
    ]
    ready = False
    results: list = []
    try:
        while True:
            await asyncio.sleep(_SUPERVISE_POLL_SECONDS)
            if not ready and tcp_server.started and uds_server.started:
                ready = True
                if ready_event is not None:
                    ready_event.set()
            if parent_pid is not None and os.getppid() != parent_pid:
                _LOGGER.warning("parent process %s is gone — shutting down", parent_pid)
                request_shutdown()
            if any(task.done() for task in tasks):
                break
        # One listener is gone (requested shutdown or a crash) — never orphan the other.
        request_shutdown()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        request_shutdown()
        for task in tasks:
            if not task.done():
                task.cancel()
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result


async def run_dual_server(
    settings: Settings,
    *,
    frontend_dist: str | Path | None = None,
    install_signals: bool = True,
    ready_event: asyncio.Event | None = None,
    watch_parent: bool = False,
) -> None:
    """Run the browser app on TCP and the control app on a 0600 unix socket."""
    if not settings.logos_mode:
        raise RuntimeError(
            "Refusing to start the Logos engine without KINDESK_LOGOS_MODE=true."
        )
    if not settings.uds_path or not settings.uds_path.strip():
        raise RuntimeError("Refusing to start the Logos engine without KINDESK_UDS_PATH.")
    try:
        control_token = validate_control_token(settings.control_token)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    # Fail closed on auth / Logos misconfiguration before touching the filesystem.
    _validate_auth_settings(settings)

    uds_path = Path(settings.uds_path)
    os.umask(0o077)

    parent_pid = _arm_parent_death_guard() if watch_parent else None
    lock_fd = acquire_vault_lock(Path(settings.data_dir))

    tcp_sock: socket.socket | None = None
    uds_sock: socket.socket | None = None
    uds_id: tuple[int, int] | None = None
    servers: list[uvicorn.Server] = []
    shutdown_requests = 0
    runtime = None

    def request_shutdown() -> None:
        for server in servers:
            server.should_exit = True

    def trigger_shutdown() -> None:
        """Graceful shutdown first; a second signal (or control call) forces it."""
        nonlocal shutdown_requests
        shutdown_requests += 1
        # Wake every open /events stream so it closes instead of pinning shutdown.
        if runtime is not None:
            runtime.ingestion_worker.notify_shutdown()
        if shutdown_requests >= 2:
            for server in servers:
                server.should_exit = True
                server.force_exit = True
            return
        request_shutdown()

    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    try:
        runtime = build_runtime(settings)
        prepare_uds_path(uds_path)
        # Both listeners are bound before engine_lifespan: a busy port or a taken
        # socket path aborts before init_db() / ingestion_worker.start() touch the vault.
        tcp_sock = bind_tcp_socket(settings.effective_host, settings.port)
        uds_sock, uds_id = bind_uds_socket(uds_path)

        if install_signals:
            # Before engine_lifespan: a SIGTERM during migration must still shut down.
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, trigger_shutdown)
                installed.append(sig)

        async with engine_lifespan(settings, runtime):
            browser_app = create_app(
                settings=settings, frontend_dist=frontend_dist, runtime=runtime
            )
            control_app = create_control_app(
                runtime=runtime,
                control_token=control_token,
                shutdown_callback=trigger_shutdown,
            )
            tcp_server = _make_server(
                browser_app, host=settings.effective_host, port=settings.port
            )
            uds_server = _make_server(control_app, uds=str(uds_path))
            servers.extend((tcp_server, uds_server))
            # Apply any SIGTERM/SIGINT that arrived while startup was still running.
            if shutdown_requests >= 2:
                for server in servers:
                    server.should_exit = True
                    server.force_exit = True
            elif shutdown_requests == 1:
                request_shutdown()

            await _supervise(
                tcp_server,
                uds_server,
                tcp_sock,
                uds_sock,
                ready_event,
                request_shutdown,
                parent_pid,
            )
    finally:
        for sig in installed:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.remove_signal_handler(sig)
        for sock in (tcp_sock, uds_sock):
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()
        if uds_id is not None:
            # Only ever unlink the socket this process bound — never a replacement.
            cleanup_uds_path(uds_path, expected_id=uds_id)
        _release_vault_lock(lock_fd)


def main() -> None:
    """CLI entry point: ``python -m backend.launcher``."""
    asyncio.run(
        run_dual_server(
            Settings(logos_mode=True, disable_dotenv=True),
            watch_parent=True,
        )
    )


if __name__ == "__main__":  # pragma: no cover - process entry point
    main()
