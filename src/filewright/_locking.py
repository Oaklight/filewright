"""Bounded thread and cooperating-process coordination for file mutations.

Only active paths retain thread-lock entries.  Process locks live in a
per-user temporary directory, so they do not litter target directories.  Lock
failure is fatal: callers must never continue with an uncoordinated mutation.
Non-cooperating writers can still bypass these advisory locks.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

if os.name == "nt":  # pragma: no cover - exercised on Windows
    import msvcrt
else:
    import fcntl


class LockError(RuntimeError):
    """Raised when thread/process coordination cannot be established."""


class _Entry:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.references = 0


# Keys exist only while at least one thread owns or waits for the lock.
_path_locks: dict[str, _Entry] = {}
_path_locks_guard = threading.Lock()
_MAX_TRACKED_PATHS = 4096


def canonical_key(path: str) -> str:
    """Return the stable coordination key for *path*."""
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _lock_directory() -> Path:
    uid = "windows" if os.name == "nt" else str(os.getuid())
    directory = Path(tempfile.gettempdir()) / f"filewright-locks-{uid}"
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        st = directory.lstat()
        if not directory.is_dir() or directory.is_symlink():
            raise LockError(f"Unsafe lock directory: {directory}")
        if os.name != "nt" and (st.st_uid != os.getuid() or st.st_mode & 0o077):
            raise LockError(f"Unsafe lock directory permissions: {directory}")
    except OSError as exc:
        raise LockError(f"Cannot create lock directory: {directory}") from exc
    return directory


def _lock_path(path: str) -> Path:
    digest = hashlib.sha256(canonical_key(path).encode("utf-8")).hexdigest()
    return _lock_directory() / f"{digest}.lock"


def _open_lock_file(path: str):
    lock_path = _lock_path(path)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o600)
        if os.name == "nt" and os.fstat(fd).st_size == 0:  # pragma: no cover
            os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
        return fd
    except OSError as exc:
        raise LockError(f"Cannot open process lock: {lock_path}") from exc


def _acquire_process_lock(fd: int) -> None:
    try:
        if os.name == "nt":  # pragma: no cover - exercised on Windows
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    return
                except OSError:
                    time.sleep(0.05)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as exc:
        raise LockError("Cannot acquire process lock") from exc


def _release_process_lock(fd: int) -> None:
    try:
        if os.name == "nt":  # pragma: no cover - exercised on Windows
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError as exc:
        raise LockError("Cannot release process lock") from exc
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


@contextlib.contextmanager
def _thread_lock(path: str) -> Iterator[None]:
    key = canonical_key(path)
    with _path_locks_guard:
        entry = _path_locks.get(key)
        if entry is None:
            if len(_path_locks) >= _MAX_TRACKED_PATHS:
                raise LockError("Too many concurrently locked paths")
            entry = _Entry()
            _path_locks[key] = entry
        entry.references += 1
    acquired = False
    try:
        entry.lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            entry.lock.release()
        with _path_locks_guard:
            entry.references -= 1
            if entry.references == 0 and _path_locks.get(key) is entry:
                del _path_locks[key]


@contextlib.contextmanager
def _process_lock(path: str) -> Iterator[None]:
    fd = _open_lock_file(path)
    acquired = False
    try:
        _acquire_process_lock(fd)
        acquired = True
        yield
    finally:
        if acquired:
            _release_process_lock(fd)
        else:
            with contextlib.suppress(OSError):
                os.close(fd)


@contextlib.contextmanager
def path_locks(*paths: str) -> Iterator[None]:
    """Lock one or more paths in stable order across threads and processes."""
    unique = sorted({canonical_key(path) for path in paths})
    if not unique:
        yield
        return
    # Acquire every thread lock before every process lock.  The stable order
    # prevents deadlocks for two-path operations such as move.
    with contextlib.ExitStack() as stack:
        for key in unique:
            stack.enter_context(_thread_lock(key))
        for key in unique:
            stack.enter_context(_process_lock(key))
        yield


@contextlib.contextmanager
def path_lock(path: str) -> Iterator[None]:
    """Compatibility shorthand for :func:`path_locks`."""
    with path_locks(path):
        yield


__all__ = [
    "LockError",
    "canonical_key",
    "path_lock",
    "path_locks",
]
