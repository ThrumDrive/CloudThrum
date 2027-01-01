"""Private per-user advisory instance locking with complementary lstat+fstat checks."""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path

from cloudthrum.core._fs_safety import (
    UnsafePathError,
    open_private_regular_file,
    validate_private_directory,
)


class LockAcquisitionError(RuntimeError):
    """Raised when the advisory instance lock cannot be acquired safely."""


class InstanceLock:
    """Per-user advisory flock held for the application's lifetime.

    Note: External clients that do not honor this advisory lock can still
    race, and same-UID concurrent mutations between checks cannot be prevented
    atomically in user space.
    """

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = lock_file
        self._fd: int | None = None

    @property
    def is_acquired(self) -> bool:
        """Return True while this instance holds the advisory lock."""
        return self._fd is not None

    def acquire(self) -> bool:
        """Attempt non-blocking exclusive advisory lock acquisition."""
        if self._fd is not None:
            return True

        try:
            validate_private_directory(self.lock_file.parent)
        except (OSError, UnsafePathError) as exc:
            raise LockAcquisitionError(
                f"Unable to prepare lock directory {self.lock_file.parent}: {exc}"
            ) from exc

        fd: int | None = None
        try:
            fd = open_private_regular_file(
                self.lock_file, os.O_RDWR, "lock file"
            )
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except UnsafePathError as exc:
            raise LockAcquisitionError(str(exc)) from exc
        except OSError as exc:
            if fd is not None:
                self._safe_close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise LockAcquisitionError(
                f"Unable to lock {self.lock_file}: {exc}"
            ) from exc

        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass

        self._fd = fd
        return True

    def release(self) -> None:
        """Release the advisory lock if currently held."""
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        self._safe_close(fd)

    @staticmethod
    def _safe_close(fd: int) -> None:
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> InstanceLock:
        if not self.acquire():
            raise LockAcquisitionError(
                f"Another CloudThrum instance holds {self.lock_file}."
            )
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()
