"""Tests for bounded private rotating logger and error resilience."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from cloudthrum.core.logging_utils import PrivateRotatingLogger


class PrivateRotatingLoggerTests(unittest.TestCase):
    def test_rotation_bounds_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "state" / "cloudthrum.log"
            logger = PrivateRotatingLogger(log_file, max_bytes=120, backup_count=2)
            for idx in range(25):
                self.assertTrue(logger.write_line(f"entry-{idx:02d}-" + ("x" * 20)))
            logger.close()

            files = sorted(p.name for p in log_file.parent.iterdir())
            self.assertIn("cloudthrum.log", files)
            self.assertLessEqual(len(files), 3)

    def test_unwritable_path_does_not_crash_or_block_close(self) -> None:
        errors: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "not_a_dir"
            blocker.write_text("file", encoding="utf-8")
            log_file = blocker / "cloudthrum.log"

            logger = PrivateRotatingLogger(log_file, on_error=errors.append)
            self.assertFalse(logger.write_line("hello"))
            self.assertIsNotNone(logger.last_error)
            self.assertEqual(len(errors), 1)
            logger.close()


if __name__ == "__main__":
    unittest.main()
