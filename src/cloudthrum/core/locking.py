"""Private per-user advisory instance locking."""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path


class LockAcquisitionError(RuntimeError):
    """Raised when the advisory instance lock cannot be acquired."""


class InstanceLock:
    """Per-user advisory flock held for the application's lifetime.

    Note: External clients that do not honor this advisory lock can still
    race; this mechanism does not claim universal exclusion.
    """

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = lock_file
        self._fd: int | None = None

    @property
    def is_acquired(self) -> bool:
        """Return True while this instance holds the advisory lock."""
        return self._fd is not None

    def acquire(self) -> bool:
        """Attempt non-blocking exclusive advisory lock acquisition.

        Returns True if acquired, False if another CloudThrum instance holds it.
        Raises LockAcquisitionError on unexpected filesystem/permission failures.
        """
        if self._fd is not None:
            return True

        try:
            self.lock_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.lock_file.parent, 0o700)
            fd = os.open(
                self.lock_file,
                os.O_CREAT | os.O_RDWR,
                0o600,
            )
            os.chmod(self.lock_file, 0o600)
        except OSError as exc:
            raise LockAcquisitionError(
                f"Unable to open instance lock file {self.lock_file}: {exc}"
            ) from exc

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise LockAcquisitionError(
                f"Unable to lock {self.lock_file}: {exc}"
            ) from exc

        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            # Advisory metadata write failure does not invalidate the flock.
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
