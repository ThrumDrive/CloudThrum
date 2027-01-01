"""Tests for bounded private rotating logger and adverse error handling."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_symlink_log_rejected_and_emit_error_propagates(self) -> None:
        errors: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "real.log"
            real.write_text("", encoding="utf-8")
            sym = base / "state" / "cloudthrum.log"
            sym.parent.mkdir(mode=0o700)
            sym.symlink_to(real)

            logger = PrivateRotatingLogger(sym, on_error=errors.append)
            self.assertFalse(logger.write_line("test"))
            self.assertIsNotNone(logger.last_error)
            logger.close()

            # Injected handler write/rotation error must return False and record error.
            errors2: list[str] = []
            good_log = base / "state2" / "cloudthrum.log"
            logger2 = PrivateRotatingLogger(good_log, on_error=errors2.append)
            self.assertTrue(logger2.write_line("refresh_token=secret123"))
            assert logger2._handler is not None
            with patch.object(
                logger2._handler, "emit", side_effect=OSError("disk full")
            ):
                self.assertFalse(logger2.write_line("second line"))
                self.assertIsNotNone(logger2.last_error)
                self.assertEqual(len(errors2), 1)
            logger2.close()

            content = good_log.read_text(encoding="utf-8")
            self.assertNotIn("secret123", content)
            self.assertIn("[REDACTED]", content)

    def test_credential_value_redaction_and_hardlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            log_file = base / "state" / "cloudthrum.log"
            logger = PrivateRotatingLogger(log_file)
            self.assertTrue(logger.write_line("refresh_token=super_secret_abc"))
            self.assertTrue(logger.write_line('{"access_token": "tok_xyz_123"}'))
            self.assertTrue(logger.write_line("Authorization: Bearer my_bearer_999"))
            self.assertTrue(logger.write_line("-----BEGIN RSA PRIVATE KEY-----"))
            logger.close()

            content = log_file.read_text(encoding="utf-8")
            for secret in ("super_secret_abc", "tok_xyz_123", "my_bearer_999", "PRIVATE KEY"):
                self.assertNotIn(secret, content)
            self.assertIn("[SUPPRESSED SENSITIVE RECORD]", content)

            # Hardlink log file must be rejected.
            hardlinked = base / "state2" / "cloudthrum.log"
            hardlinked.parent.mkdir(mode=0o700)
            os.link(log_file, hardlinked)
            logger2 = PrivateRotatingLogger(hardlinked)
            self.assertFalse(logger2.write_line("should fail"))
            self.assertIn("hardlinked", (logger2.last_error or "").lower())
            logger2.close()

    def test_open_descriptor_replacement_and_lstat_fstat_discrepancy_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            log_file = base / "state" / "cloudthrum.log"
            log_file.parent.mkdir(mode=0o700)
            log_file.write_bytes(b"original-bytes")
            os.chmod(log_file, 0o640)
            real_lstat = os.lstat(log_file)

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
                logger = PrivateRotatingLogger(log_file)
                self.assertFalse(logger.write_line("blocked"))
                self.assertIsNotNone(logger.last_error)
                logger.close()

            self.assertEqual(log_file.read_bytes(), b"original-bytes")
            self.assertEqual(stat.S_IMODE(os.stat(log_file).st_mode), 0o640)

            # Open validly, then replace pathname under open descriptor before next write.
            live_log = base / "state2" / "cloudthrum.log"
            logger2 = PrivateRotatingLogger(live_log)
            self.assertTrue(logger2.write_line("first line"))
            replacement = base / "state2" / "replacement.log"
            replacement.write_text("untouched\n", encoding="utf-8")
            os.replace(replacement, live_log)

            self.assertFalse(logger2.write_line("should be blocked"))
            self.assertIsNotNone(logger2.last_error)
            self.assertEqual(live_log.read_text(encoding="utf-8"), "untouched\n")
            logger2.close()


if __name__ == "__main__":
    unittest.main()
