"""Tests for private per-user advisory instance locking."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
