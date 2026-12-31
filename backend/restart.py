"""In-place process restart after a confirmed restore.

The standalone server sets a flag and sends SIGTERM to itself. Uvicorn stops
cleanly, the lifespan releases every lock, then the process replaces itself with
the same command line using ``execv``. The PID, environment and working
directory stay the same.
"""
from __future__ import annotations

import asyncio
import os
import signal
import sys

_requested = False
_streaming_tasks: set[asyncio.Task] = set()


def _args() -> list[str]:
    args = list(getattr(sys, "orig_argv", []) or [])
    args.extend(sys.argv)
    return args


def can_restart() -> bool:
    """False when in-place exec restart would not be safe or useful."""
    if "pytest" in sys.modules:
        return False
    if "starlette.testclient" in sys.modules or "fastapi.testclient" in sys.modules:
        return False
    try:
        import multiprocessing

        if multiprocessing.parent_process() is not None:
            return False
    except Exception:
        pass
    for arg in _args():
        if arg == "-c":
            return False
        if arg == "--workers" or arg.startswith("--workers="):
            return False
        if arg == "--reload" or arg.startswith("--reload="):
            return False
    return True


def is_restart_requested() -> bool:
    return _requested


def register_streaming_task(task: asyncio.Task | None = None) -> asyncio.Task | None:
    if task is None:
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return None
    if task is not None:
        _streaming_tasks.add(task)
    return task


def unregister_streaming_task(task: asyncio.Task | None) -> None:
    if task is not None:
        _streaming_tasks.discard(task)


def streaming_task_count() -> int:
    return len(_streaming_tasks)


def request_restart() -> None:
    """Ask the current process to stop cleanly so the lifespan can execv."""
    global _requested
    _requested = True
    try:
        os.kill(os.getpid(), signal.SIGTERM)
    except ProcessLookupError:
        pass
    for task in list(_streaming_tasks):
        if not task.done():
            try:
                task.cancel()
            except Exception:
                pass


def reset_restart_state() -> None:
    global _requested
    _requested = False
    _streaming_tasks.clear()


def _close_inherited_fds() -> None:
    try:
        entries = os.listdir("/proc/self/fd")
    except OSError:
        return
    for entry in entries:
        try:
            fd = int(entry)
        except ValueError:
            continue
        if fd > 2:
            try:
                os.close(fd)
            except OSError:
                pass


def perform_restart() -> None:
    """Replace this process with the same command. Never returns."""
    if not _requested:
        return
    _close_inherited_fds()
    orig = list(getattr(sys, "orig_argv", []) or [])
    argv = [sys.executable, *orig[1:]] if orig else [sys.executable, *sys.argv]
    try:
        os.execv(sys.executable, argv)
    except BaseException:
        os._exit(75)
