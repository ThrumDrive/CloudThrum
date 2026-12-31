"""Tests for selective-profile preflight, safety checks, and process inspection."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudthrum.core.process_check import (
    PgrepProcessInspector,
    ProcessCheckResult,
    ProcessCheckStatus,
)
from cloudthrum.core.profile import (
    ProfileConfig,
    default_personal_profile,
    validate_profile_preflight,
)


class _StubInspector:
    def __init__(self, result: ProcessCheckResult) -> None:
        self._result = result

    def check_competing(self) -> ProcessCheckResult:
        return self._result


def _write_valid_selective_config(
    conf_dir: Path,
    sync_dir: Path,
    extra_config: str = "",
    sync_list: str = "/Googlebook-Sync-Test/\n!/*\n",
) -> None:
    conf_dir.mkdir(parents=True, exist_ok=True)
    (conf_dir / "config").write_text(
        f'sync_dir = "{sync_dir}"\n{extra_config}',
        encoding="utf-8",
    )
    (conf_dir / "sync_list").write_text(sync_list, encoding="utf-8")


def _make_fake_onedrive(directory: Path) -> Path:
    fake_bin = directory / "onedrive"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(fake_bin, 0o755)
    return fake_bin


class ProfileAndPreflightTests(unittest.TestCase):
    def test_default_personal_profile_paths_and_no_token_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            conf = home / ".config" / "onedrive-personal"
            sync_dir = home / "OneDrive-Personal"
            _write_valid_selective_config(conf, sync_dir)
            # Create a sentinel token file with mode 0o000; preflight must not read it.
            token = conf / "refresh_token"
            token.write_text("secret-token", encoding="utf-8")
            os.chmod(token, 0o000)
            try:
                fake_bin = _make_fake_onedrive(home)
                profile = default_personal_profile(
                    home=home,
                    executable_resolver=lambda _name: str(fake_bin),
                )
                self.assertEqual(profile.name, "personal")
                self.assertEqual(profile.config_dir, conf)
                self.assertEqual(profile.sync_dir, sync_dir)
                self.assertEqual(
                    profile.state_dir,
                    home / ".local" / "state" / "onedrive-personal",
                )

                result = validate_profile_preflight(
                    profile,
                    _StubInspector(
                        ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")
                    ),
                )
                self.assertTrue(result.ok, result.reason)
            finally:
                os.chmod(token, 0o600)

    def test_missing_backend_executable_blocks_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_valid_selective_config(
                home / ".config" / "onedrive-personal",
                home / "OneDrive-Personal",
            )
            profile = default_personal_profile(
                home=home,
                executable_resolver=lambda _name: None,
            )
            result = validate_profile_preflight(
                profile,
                _StubInspector(ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")),
            )
            self.assertFalse(result.ok)
            self.assertIn("not found", result.reason)

    def test_missing_config_dir_blocks_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_bin = _make_fake_onedrive(home)
            profile = ProfileConfig(
                name="personal",
                display_name="Personal",
                config_dir=home / "missing-conf",
                sync_dir=home / "OneDrive-Personal",
                state_dir=home / "state",
                lock_file=home / "state" / "cloudthrum.lock",
                log_file=home / "state" / "cloudthrum.log",
                backend_executable=str(fake_bin),
            )
            result = validate_profile_preflight(
                profile,
                _StubInspector(ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")),
            )
            self.assertFalse(result.ok)
            self.assertIn("missing or invalid", result.reason)

    def test_competing_process_blocks_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_valid_selective_config(
                home / ".config" / "onedrive-personal",
                home / "OneDrive-Personal",
            )
            fake_bin = _make_fake_onedrive(home)
            profile = default_personal_profile(
                home=home,
                executable_resolver=lambda _name: str(fake_bin),
            )
            result = validate_profile_preflight(
                profile,
                _StubInspector(
                    ProcessCheckResult(
                        ProcessCheckStatus.COMPETING_FOUND,
                        "Another OneDrive process is already running (PIDs: 1234).",
                        pids=(1234,),
                    )
                ),
            )
            self.assertFalse(result.ok)
            self.assertIn("already running", result.reason)

    def test_pgrep_inspector_handles_clear_competing_and_failure(self) -> None:
        inspector = PgrepProcessInspector()

        with patch("subprocess.run") as run_mock:
            run_mock.return_value = subprocess.CompletedProcess(
                args=["pgrep", "-x", "onedrive"], returncode=1, stdout="", stderr=""
            )
            self.assertEqual(inspector.check_competing().status, ProcessCheckStatus.CLEAR)

        with patch("subprocess.run") as run_mock:
            run_mock.return_value = subprocess.CompletedProcess(
                args=["pgrep", "-x", "onedrive"],
                returncode=0,
                stdout="4321\n",
                stderr="",
            )
            res = inspector.check_competing()
            self.assertEqual(res.status, ProcessCheckStatus.COMPETING_FOUND)
            self.assertEqual(res.pids, (4321,))

        with patch("subprocess.run", side_effect=OSError("pgrep missing")):
            res = inspector.check_competing()
            self.assertEqual(res.status, ProcessCheckStatus.INSPECTION_FAILED)
            self.assertFalse(res.is_clear)

        with patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["pgrep"], timeout=5.0),
        ):
            res = inspector.check_competing()
            self.assertEqual(res.status, ProcessCheckStatus.INSPECTION_FAILED)
            self.assertFalse(res.is_clear)

    def test_fail_closed_missing_config_or_sync_list_or_root_exclusion(self) -> None:
        clear = _StubInspector(ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear"))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_bin = _make_fake_onedrive(home)
            conf = home / ".config" / "onedrive-personal"
            sync_dir = home / "OneDrive-Personal"
            conf.mkdir(parents=True)
            profile = default_personal_profile(
                home=home, executable_resolver=lambda _n: str(fake_bin)
            )

            # Missing config file
            self.assertFalse(validate_profile_preflight(profile, clear).ok)

            # Missing sync_list
            (conf / "config").write_text(f'sync_dir = "{sync_dir}"\n', encoding="utf-8")
            self.assertFalse(validate_profile_preflight(profile, clear).ok)

            # Empty sync_list
            (conf / "sync_list").write_text("# comment only\n", encoding="utf-8")
            self.assertFalse(validate_profile_preflight(profile, clear).ok)

            # Literal-only sync_list with default sync_root_files (omitted = false in 2.5.12) passes.
            (conf / "sync_list").write_text("/Googlebook-Sync-Test/\n", encoding="utf-8")
            self.assertTrue(validate_profile_preflight(profile, clear).ok)

            # Explicit sync_root_files = "true" must fail closed.
            (conf / "config").write_text(
                f'sync_dir = "{sync_dir}"\nsync_root_files = "true"\n',
                encoding="utf-8",
            )
            res = validate_profile_preflight(profile, clear)
            self.assertFalse(res.ok)
            self.assertIn("sync_root_files", res.reason)

            # Accepted when sync_root_files = "false" is explicitly set in config.
            (conf / "config").write_text(
                f'sync_dir = "{sync_dir}"\nsync_root_files = "false"\n',
                encoding="utf-8",
            )
            self.assertTrue(validate_profile_preflight(profile, clear).ok)

    def test_unsafe_options_mismatched_sync_dir_ambiguous_keys_and_symlinks(self) -> None:
        clear = _StubInspector(ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear"))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_bin = _make_fake_onedrive(home)
            conf = home / ".config" / "onedrive-personal"
            sync_dir = home / "OneDrive-Personal"
            profile = default_personal_profile(
                home=home, executable_resolver=lambda _n: str(fake_bin)
            )

            for unsafe in ('skip_symlinks = "maybe"\n', 'application_id = "custom"\n'):
                _write_valid_selective_config(conf, sync_dir, extra_config=unsafe)
                res = validate_profile_preflight(profile, clear)
                self.assertFalse(res.ok)

            # Mismatched sync_dir
            _write_valid_selective_config(conf, home / "OtherFolder")
            res = validate_profile_preflight(profile, clear)
            self.assertFalse(res.ok)
            self.assertIn("does not match", res.reason)

            # Duplicate/ambiguous key
            _write_valid_selective_config(
                conf, sync_dir, extra_config=f'sync_dir = "{sync_dir}"\n'
            )
            res = validate_profile_preflight(profile, clear)
            self.assertFalse(res.ok)
            self.assertIn("duplicate", res.reason.lower())

            # Symlink sync_list rejected
            _write_valid_selective_config(conf, sync_dir)
            target = home / "real_sync_list"
            target.write_text("/Googlebook-Sync-Test/\n!/*\n", encoding="utf-8")
            (conf / "sync_list").unlink()
            (conf / "sync_list").symlink_to(target)
            res = validate_profile_preflight(profile, clear)
            self.assertFalse(res.ok)
            self.assertIn("symlink", res.reason.lower())

    def test_broad_wildcard_and_traversal_sync_list_rules_rejected(self) -> None:
        clear = _StubInspector(ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear"))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_bin = _make_fake_onedrive(home)
            conf = home / ".config" / "onedrive-personal"
            sync_dir = home / "OneDrive-Personal"
            profile = default_personal_profile(
                home=home, executable_resolver=lambda _n: str(fake_bin)
            )
            for bad_rule in ("/*\n!/*\n", "/Documents/*\n!/*\n", "/\n!/*\n", "/../escape\n!/*\n", "/Googlebook-Sync-Test/\n!/other\n!/*\n"):
                _write_valid_selective_config(conf, sync_dir, sync_list=bad_rule)
                res = validate_profile_preflight(profile, clear)
                self.assertFalse(res.ok, f"Expected rejection for {bad_rule!r}")

    def test_fifo_config_rejected_without_blocking(self) -> None:
        clear = _StubInspector(ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear"))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_bin = _make_fake_onedrive(home)
            conf = home / ".config" / "onedrive-personal"
            sync_dir = home / "OneDrive-Personal"
            _write_valid_selective_config(conf, sync_dir)
            (conf / "config").unlink()
            os.mkfifo(conf / "config")
            profile = default_personal_profile(
                home=home, executable_resolver=lambda _n: str(fake_bin)
            )
            res = validate_profile_preflight(profile, clear)
            self.assertFalse(res.ok)
            self.assertIn("regular file", res.reason)

    def test_qualified_personal_onedrive_profile_accepted_without_edits(self) -> None:
        clear = _StubInspector(ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear"))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_bin = _make_fake_onedrive(home)
            conf = home / ".config" / "onedrive-personal"
            sync_dir = home / "OneDrive-Personal"
            conf.mkdir(parents=True)
            config_bytes = (
                f'sync_dir = "{sync_dir}"\n'
                'threads = "3"\n'
                'no_remote_delete = "false"\n'
                'skip_symlinks = "true"\n'
                'monitor_interval = "300"\n'
                'use_recycle_bin = "true"\n'
            ).encode("utf-8")
            sync_list_bytes = b"/Googlebook-Sync-Test/\n"
            (conf / "config").write_bytes(config_bytes)
            (conf / "sync_list").write_bytes(sync_list_bytes)

            profile = default_personal_profile(
                home=home, executable_resolver=lambda _n: str(fake_bin)
            )
            res = validate_profile_preflight(profile, clear)
            self.assertTrue(res.ok, res.reason)
            self.assertEqual((conf / "config").read_bytes(), config_bytes)
            self.assertEqual((conf / "sync_list").read_bytes(), sync_list_bytes)


if __name__ == "__main__":
    unittest.main()
