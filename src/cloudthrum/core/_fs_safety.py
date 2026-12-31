"""Complementary pathname and descriptor validation for private regular files."""

from __future__ import annotations

import os
import stat
from pathlib import Path


class UnsafePathError(OSError):
    """Raised when a path or open descriptor fails private-file safety checks."""


def validate_private_directory(directory: Path) -> None:
    """Create or validate a private 0o700 directory with no symlinks and safe UID."""
    for candidate in reversed([directory, *directory.parents]):
        if candidate.is_symlink():
            raise UnsafePathError(f"Refusing symlink in directory path: {candidate}")

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise UnsafePathError(f"Directory must not be a symlink: {directory}")

    st = os.lstat(directory)
    if not stat.S_ISDIR(st.st_mode):
        raise UnsafePathError(f"Path is not a directory: {directory}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise UnsafePathError(
            f"Directory has unsafe ownership (uid {st.st_uid}): {directory}"
        )
    os.chmod(directory, 0o700)


def validate_open_descriptor_matches_path(fd: int, path: Path, label: str) -> None:
    """Verify open `fd` and `lstat(path)` agree on regular file, nlink==1, UID, dev/ino."""
    fst = os.fstat(fd)
    if not stat.S_ISREG(fst.st_mode):
        raise UnsafePathError(f"{label} descriptor is not a regular file: {path}")
    if fst.st_nlink != 1:
        raise UnsafePathError(
            f"Refusing hardlinked {label} (fstat nlink={fst.st_nlink}): {path}"
        )
    if hasattr(os, "getuid") and fst.st_uid != os.getuid():
        raise UnsafePathError(
            f"{label} descriptor has unsafe ownership (uid {fst.st_uid}): {path}"
        )

    pst = os.lstat(path)
    if stat.S_ISLNK(pst.st_mode):
        raise UnsafePathError(f"Refusing symlink {label}: {path}")
    if not stat.S_ISREG(pst.st_mode):
        raise UnsafePathError(f"{label} is not a regular file: {path}")
    if pst.st_nlink != 1:
        raise UnsafePathError(
            f"Refusing hardlinked {label} (lstat nlink={pst.st_nlink}): {path}"
        )
    if hasattr(os, "getuid") and pst.st_uid != os.getuid():
        raise UnsafePathError(
            f"{label} has unsafe ownership (uid {pst.st_uid}): {path}"
        )
    if (pst.st_dev, pst.st_ino) != (fst.st_dev, fst.st_ino):
        raise UnsafePathError(
            f"{label} pathname was replaced after open: {path}"
        )


def open_private_regular_file(path: Path, extra_flags: int, label: str) -> int:
    """Safely open a private 0o600 regular file using complementary lstat + fstat."""
    try:
        pre = os.lstat(path)
    except FileNotFoundError:
        pre = None

    if pre is not None:
        if stat.S_ISLNK(pre.st_mode):
            raise UnsafePathError(f"Refusing symlink {label}: {path}")
        if not stat.S_ISREG(pre.st_mode):
            raise UnsafePathError(f"{label} is not a regular file: {path}")
        if pre.st_nlink != 1:
            raise UnsafePathError(
                f"Refusing hardlinked {label} (lstat nlink={pre.st_nlink}): {path}"
            )
        if hasattr(os, "getuid") and pre.st_uid != os.getuid():
            raise UnsafePathError(
                f"{label} has unsafe ownership (uid {pre.st_uid}): {path}"
            )

    flags = extra_flags | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    fd = os.open(path, flags, 0o600)
    try:
        validate_open_descriptor_matches_path(fd, path, label)
        os.fchmod(fd, 0o600)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd
