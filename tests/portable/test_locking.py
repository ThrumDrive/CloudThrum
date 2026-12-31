"""Tests for private per-user advisory instance locking."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cloudthrum.core.locking import InstanceLock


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

            # Verify private permissions when filesystem supports POSIX modes.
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


if __name__ == "__main__":
    unittest.main()
