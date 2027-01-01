"""Tests for private per-user advisory instance locking."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudthrum.core.locking import InstanceLock, LockAcquisitionError


class InstanceLockTests(unittest.TestCase):
    def test_acquire_rejects_duplicate_and_allows_reacquire_after_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            lock_path = state_dir / "cloudthrum.lock"

            lock1 = InstanceLock(lock_path)
            lock2 = InstanceLock(lock_path)

            self.assertTrue(lock1.acquire())
            self.assertTrue(lock1.is_acquired)
            self.assertFalse(lock2.acquire())
            self.assertFalse(lock2.is_acquired)

            dir_mode = stat.S_IMODE(os.stat(state_dir).st_mode)
            file_mode = stat.S_IMODE(os.stat(lock_path).st_mode)
            if os.name == "posix" and not str(lock_path).startswith("/mnt/shared"):
                self.assertEqual(dir_mode, 0o700)
                self.assertEqual(file_mode, 0o600)

            lock1.release()
            self.assertFalse(lock1.is_acquired)
            self.assertTrue(lock2.acquire())
            lock2.release()

    def test_cross_process_duplicate_lock_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "state" / "cloudthrum.lock"
            lock1 = InstanceLock(lock_path)
            self.assertTrue(lock1.acquire())
            try:
                src_dir = Path(__file__).resolve().parents[2] / "src"
                env = os.environ.copy()
                env["PYTHONPATH"] = str(src_dir)
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            "from pathlib import Path; "
                            "from cloudthrum.core.locking import InstanceLock; "
                            f"ok = InstanceLock(Path({str(lock_path)!r})).acquire(); "
                            "raise SystemExit(0 if not ok else 2)"
                        ),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                lock1.release()

    def test_symlink_and_nonregular_lock_targets_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "real.lock"
            target.write_text("", encoding="utf-8")
            symlink_lock = base / "state" / "cloudthrum.lock"
            symlink_lock.parent.mkdir(mode=0o700)
            symlink_lock.symlink_to(target)

            with self.assertRaises(LockAcquisitionError):
                InstanceLock(symlink_lock).acquire()

            fifo_lock = base / "state" / "fifo.lock"
            os.mkfifo(fifo_lock)
            with self.assertRaises(LockAcquisitionError):
                InstanceLock(fifo_lock).acquire()

            hardlink_lock = base / "state" / "hardlink.lock"
            os.link(target, hardlink_lock)
            with self.assertRaises(LockAcquisitionError):
                InstanceLock(hardlink_lock).acquire()

    def test_injected_lstat_nlink_discrepancy_and_post_open_replacement_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lock_path = base / "state" / "cloudthrum.lock"
            lock_path.parent.mkdir(mode=0o700)
            lock_path.write_bytes(b"keep-bytes")
            os.chmod(lock_path, 0o640)
            real_lstat = os.lstat(lock_path)

            # Reproduce Apps Lab discrepancy: lstat reports nlink=2 while fstat reports nlink=1.
            fake_lstat = os.stat_result(
                (
                    real_lstat.st_mode,
                    real_lstat.st_ino,
                    real_lstat.st_dev,
                    2,
                    real_lstat.st_uid,
                    real_lstat.st_gid,
                    real_lstat.st_size,
                    real_lstat.st_atime,
                    real_lstat.st_mtime,
                    real_lstat.st_ctime,
                )
            )
            with patch("cloudthrum.core._fs_safety.os.lstat", return_value=fake_lstat):
                with self.assertRaises(LockAcquisitionError):
                    InstanceLock(lock_path).acquire()

            self.assertEqual(lock_path.read_bytes(), b"keep-bytes")
            self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o640)

            # Simulate post-open pathname replacement (different inode on post-open lstat).
            replaced_lstat = os.stat_result(
                (
                    real_lstat.st_mode,
                    real_lstat.st_ino + 999,
                    real_lstat.st_dev,
                    1,
                    real_lstat.st_uid,
                    real_lstat.st_gid,
                    real_lstat.st_size,
                    real_lstat.st_atime,
                    real_lstat.st_mtime,
                    real_lstat.st_ctime,
                )
            )
            with patch(
                "cloudthrum.core._fs_safety.os.lstat",
                side_effect=[real_lstat, replaced_lstat],
            ):
                with self.assertRaises(LockAcquisitionError):
                    InstanceLock(lock_path).acquire()

            self.assertEqual(lock_path.read_bytes(), b"keep-bytes")
            self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o640)


if __name__ == "__main__":
    unittest.main()
