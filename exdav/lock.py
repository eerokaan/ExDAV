"""POSIX single-process locking.

Every command that opens the database applies log retention, so every such
command takes the lock. A second process must not wait: cron overlaps are
normal and a queue of blocked ExDAV processes is worse than one skipped run.
"""

from __future__ import annotations

import errno
import fcntl
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import TracebackType

from .errors import LockContentionError, LockError

_LOCK_MODE = 0o600
_UMASK_LOCK = threading.Lock()


@contextmanager
def _private_file_umask(error_type: type[Exception]) -> Iterator[None]:
    """Serialize restrictive umask use during single-threaded startup.

    The lock coordinates every ExDAV call site. Since umask is process-global,
    unrelated code cannot be isolated from it; reject use once a worker thread
    exists and keep each protected section limited to file creation.
    """
    with _UMASK_LOCK:
        current = threading.current_thread()
        if current is not threading.main_thread():
            raise error_type("private files must be opened on the main thread")
        if any(
            thread is not current and thread.is_alive()
            for thread in threading.enumerate()
        ):
            raise error_type(
                "private files must be opened before any worker threads are started"
            )
        previous = os.umask(0o077)
        try:
            yield
        finally:
            os.umask(previous)


def _open_lock_file(path: Path) -> int:
    """Open and validate a new or existing owner-only regular lock file."""
    common = os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW
    with _private_file_umask(LockError):
        fd = os.open(path, common | os.O_CREAT, _LOCK_MODE)
    try:
        details = os.fstat(fd)
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_uid != os.geteuid()
            or stat.S_IMODE(details.st_mode) != _LOCK_MODE
            or details.st_nlink != 1
        ):
            raise LockError(f"unsafe lock file {path}")
        return fd
    except BaseException:
        os.close(fd)
        raise


class ProcessLock:
    """An exclusive, nonblocking ``flock`` on a lock file.

    The lock lives on a file descriptor, so it is released by the kernel if the
    process dies. A leftover lock *file* therefore never blocks a later run;
    only a live holder does.
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return

        with _private_file_umask(LockError):
            try:
                self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            except OSError as exc:
                raise LockError(
                    f"cannot create directory for lock file {self._path}: {exc.strerror}"
                ) from None
        try:
            fd = _open_lock_file(self._path)
        except OSError as exc:
            raise LockError(f"cannot open lock file {self._path}: {exc.strerror}") from None

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except LockError:
            os.close(fd)
            raise
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise LockContentionError(
                    f"another ExDAV process is already running (lock held on {self._path})"
                ) from None
            raise LockError(f"cannot lock {self._path}: {exc.strerror}") from None

        # Purely informational: the content is never read back for decisions,
        # because a PID in a file cannot be trusted after PID reuse.
        with suppress(OSError):
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))

        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            # Closing the descriptor releases the lock regardless, so an
            # unlock failure is not worth reporting.
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            with suppress(OSError):
                os.close(fd)

    def __enter__(self) -> ProcessLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
