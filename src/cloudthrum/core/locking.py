"""Private per-user advisory instance locking with symlink, hardlink, and UID checks."""

from __future__ import annotations

import errno
import fcntl
import os
import stat
from pathlib import Path


class LockAcquisitionError(RuntimeError):
    """Raised when the advisory instance lock cannot be acquired safely."""


def _ensure_private_directory(directory: Path) -> None:
    """Create or validate a private 0o700 directory owned by the current user."""
    for candidate in reversed([directory, *directory.parents]):
        if candidate.is_symlink():
            raise LockAcquisitionError(
                f"Refusing symlink in lock directory path: {candidate}"
            )

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise LockAcquisitionError(f"Lock directory must not be a symlink: {directory}")

    st = os.lstat(directory)
    if not stat.S_ISDIR(st.st_mode):
        raise LockAcquisitionError(f"Lock path parent is not a directory: {directory}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise LockAcquisitionError(
            f"Lock directory has unsafe ownership (uid {st.st_uid}): {directory}"
        )
    os.chmod(directory, 0o700)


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
        """Attempt non-blocking exclusive advisory lock acquisition."""
        if self._fd is not None:
            return True

        try:
            _ensure_private_directory(self.lock_file.parent)
        except OSError as exc:
            raise LockAcquisitionError(
                f"Unable to prepare lock directory {self.lock_file.parent}: {exc}"
            ) from exc

        try:
            lst = os.lstat(self.lock_file)
            if stat.S_ISLNK(lst.st_mode):
                raise LockAcquisitionError(f"Refusing symlink lock file: {self.lock_file}")
            if not stat.S_ISREG(lst.st_mode):
                raise LockAcquisitionError(
                    f"Lock file is not a regular file: {self.lock_file}"
                )
        except FileNotFoundError:
            pass
        except LockAcquisitionError:
            raise
        except OSError as exc:
            raise LockAcquisitionError(
                f"Unable to stat lock file {self.lock_file}: {exc}"
            ) from exc

        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW

        fd: int | None = None
        try:
            fd = os.open(self.lock_file, flags, 0o600)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise LockAcquisitionError(
                    f"Lock file is not a regular file: {self.lock_file}"
                )
            if st.st_nlink > 1:
                raise LockAcquisitionError(
                    f"Refusing hardlinked lock file: {self.lock_file}"
                )
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise LockAcquisitionError(
                    f"Lock file has unsafe ownership (uid {st.st_uid}): {self.lock_file}"
                )
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except LockAcquisitionError:
            if fd is not None:
                self._safe_close(fd)
            raise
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
