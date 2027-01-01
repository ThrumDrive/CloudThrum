"""Tests for SyncStateMachine, MonitorController, and import safety."""

from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from cloudthrum.core.controller import MonitorController
from cloudthrum.core.history import BoundedLineBuffer
from cloudthrum.core.process_check import ProcessCheckResult, ProcessCheckStatus
from cloudthrum.core.profile import PreflightResult, default_personal_profile
from cloudthrum.core.state import ExitKind, MonitorState, StateSnapshot


class _StubInspector:
    def __init__(self, result: ProcessCheckResult) -> None:
        self._result = result

    def check_competing(self) -> ProcessCheckResult:
        return self._result


class _FakeBackend:
    def __init__(self, fail_start: bool = False) -> None:
        self.fail_start = fail_start
        self.started_with: tuple[str, list[str]] | None = None
        self.terminate_calls = 0
        self._running = False
        self._pid: int | None = None

    def start(self, executable: str, args: list[str]) -> None:
        if self.fail_start:
            raise OSError("execve failed")
        self.started_with = (executable, args)
        self._running = True
        self._pid = 9876

    def terminate(self) -> None:
        self.terminate_calls += 1

    def is_running(self) -> bool:
        return self._running

    def pid(self) -> int | None:
        return self._pid

    def mark_exited(self) -> None:
        self._running = False
        self._pid = None


class StateAndControllerTests(unittest.TestCase):
    def _make_controller(
        self,
        tmp_dir: Path,
        backend: _FakeBackend | None = None,
        inspector: _StubInspector | None = None,
        max_history: int = 1000,
        on_state_changed=None,
    ) -> tuple[MonitorController, _FakeBackend]:
        conf = tmp_dir / ".config" / "onedrive-personal"
        conf.mkdir(parents=True, exist_ok=True)
        sync_dir = tmp_dir / "OneDrive-Personal"
        (conf / "config").write_text(f'sync_dir = "{sync_dir}"\n', encoding="utf-8")
        (conf / "sync_list").write_text("/Googlebook-Sync-Test/\n!/*\n", encoding="utf-8")

        exe = tmp_dir / "onedrive"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(exe, 0o755)

        profile = default_personal_profile(
            home=tmp_dir,
            executable_resolver=lambda _n: str(exe),
        )
        fake = backend or _FakeBackend()
        insp = inspector or _StubInspector(
            ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")
        )
        ctrl = MonitorController(
            profile=profile,
            process_inspector=insp,
            backend=fake,
            history=BoundedLineBuffer(max_lines=max_history),
            on_state_changed=on_state_changed,
        )
        return ctrl, fake

    def test_entry_point_is_import_safe(self) -> None:
        pkg = importlib.import_module("cloudthrum")
        app_mod = importlib.import_module("cloudthrum.app")
        self.assertTrue(hasattr(pkg, "__version__"))
        self.assertTrue(callable(app_mod.main))

    def test_lifecycle_and_conservative_output_interpretation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, fake = self._make_controller(Path(tmp))
            self.assertTrue(ctrl.preflight_and_start())
            self.assertEqual(ctrl.snapshot().state, MonitorState.STARTING)
            self.assertIsNotNone(fake.started_with)
            assert fake.started_with is not None
            self.assertEqual(
                fake.started_with[1],
                [f"--confdir={ctrl.profile.config_dir}", "--monitor"],
            )

            ctrl.on_backend_started(9876)
            self.assertEqual(ctrl.snapshot().state, MonitorState.BACKEND_RUNNING)

            # Unknown or unanchored output must NOT establish SYNCED.
            ctrl.on_backend_output(b"Some completely unrecognized line\n")
            ctrl.on_backend_output(b"User note: Sync with OneDrive is complete\n")
            ctrl.on_backend_output(b"Sync with OneDrive is complete (not really)\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.BACKEND_RUNNING)
            self.assertIsNone(ctrl.snapshot().last_successful_sync_at)

            # Error line must transition to DEGRADED and never establish SYNCED.
            ctrl.on_backend_output(b"ERROR: Sync with OneDrive is complete (not really)\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.DEGRADED)
            self.assertIsNone(ctrl.snapshot().last_successful_sync_at)

            ctrl.on_backend_output(b"Initializing the OneDrive API...\n")
            ctrl.on_backend_output(b"Syncing changes from OneDrive...\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.INITIAL_RECONCILIATION)

            ctrl.on_backend_output(b"Sync with OneDrive is complete\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.SYNCED)
            self.assertEqual(ctrl.snapshot().last_error, "")
            self.assertIsNotNone(ctrl.snapshot().last_successful_sync_at)

            ctrl.request_stop()
            ctrl.request_stop()
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPING)
            self.assertTrue(ctrl.snapshot().shutdown_pending)
            self.assertFalse(ctrl.can_close_immediately())

            fake.mark_exited()
            ctrl.on_backend_finished(exit_code=0, crashed=False)
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPED)
            self.assertEqual(ctrl.snapshot().exit_kind, ExitKind.NORMAL)
            self.assertTrue(ctrl.can_close_immediately())
            ctrl.close_logger()

    def test_unexpected_exit_and_crash_do_not_auto_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, fake = self._make_controller(Path(tmp))
            self.assertTrue(ctrl.preflight_and_start())
            ctrl.on_backend_started(111)

            fake.mark_exited()
            ctrl.on_backend_finished(exit_code=0, crashed=False)
            self.assertEqual(ctrl.snapshot().state, MonitorState.FAILED)
            self.assertEqual(ctrl.snapshot().exit_kind, ExitKind.UNEXPECTED)

            self.assertTrue(ctrl.preflight_and_start())
            ctrl.on_backend_started(222)
            fake.mark_exited()
            ctrl.on_backend_finished(exit_code=11, crashed=True)
            self.assertEqual(ctrl.snapshot().state, MonitorState.FAILED)
            self.assertEqual(ctrl.snapshot().exit_kind, ExitKind.CRASH)
            ctrl.close_logger()

    def test_stop_during_startup_and_start_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, fake = self._make_controller(Path(tmp))
            self.assertTrue(ctrl.preflight_and_start())
            ctrl.request_stop()
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPING)
            self.assertTrue(ctrl.snapshot().shutdown_pending)

            ctrl.on_backend_started(333)
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPING)
            self.assertGreaterEqual(fake.terminate_calls, 1)

            fake.mark_exited()
            ctrl.on_backend_finished(exit_code=0, crashed=False)
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPED)

        with tempfile.TemporaryDirectory() as tmp:
            ctrl2, _ = self._make_controller(
                Path(tmp), backend=_FakeBackend(fail_start=True)
            )
            self.assertFalse(ctrl2.preflight_and_start())
            self.assertEqual(ctrl2.snapshot().state, MonitorState.FAILED)
            ctrl2.close_logger()

    def test_bounded_history_and_flush_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, fake = self._make_controller(Path(tmp), max_history=5)
            self.assertTrue(ctrl.preflight_and_start())
            ctrl.on_backend_started(444)
            for idx in range(10):
                ctrl.on_backend_output(f"line-{idx}\n".encode("utf-8"))
            ctrl.on_backend_output(b"trailing-no-newline")
            ctrl.request_stop()
            fake.mark_exited()
            ctrl.on_backend_finished(exit_code=0, crashed=False)
            lines = ctrl.history_lines()
            self.assertEqual(len(lines), 5)
            self.assertIn("trailing-no-newline", lines)
            ctrl.close_logger()

    def test_subsequent_reconciliation_timestamp_updates_and_truncated_ineligible(self) -> None:
        snapshots: list[StateSnapshot] = []
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, fake = self._make_controller(
                Path(tmp), on_state_changed=snapshots.append
            )
            self.assertTrue(ctrl.preflight_and_start())
            ctrl.on_backend_started(555)
            ctrl.on_backend_output(b"Sync with OneDrive is complete\n")
            first_ts = ctrl.snapshot().last_successful_sync_at
            self.assertIsNotNone(first_ts)

            # Subsequent activity transitions to RECONCILING, then SYNCED with updated timestamp.
            ctrl.on_backend_output(b"Syncing changes from OneDrive...\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.RECONCILING)

            ctrl.on_backend_output(b"ERROR: HTTP 403 temporary error\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.DEGRADED)
            self.assertIn("403", ctrl.snapshot().last_error)

            # Second ERROR line with different text must still notify observers.
            prev_count = len(snapshots)
            ctrl.on_backend_output(b"ERROR: Cannot connect to host\n")
            self.assertGreater(len(snapshots), prev_count)

            # Truncated success line must NOT clear DEGRADED or establish SYNCED.
            ctrl._state_machine.interpret_output_line(
                "Sync with OneDrive is complete",
                now=datetime.now(timezone.utc),
                truncated=True,
            )
            self.assertEqual(ctrl.snapshot().state, MonitorState.DEGRADED)

            ctrl.on_backend_output(b"Sync with OneDrive is complete\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.SYNCED)
            self.assertEqual(ctrl.snapshot().last_error, "")
            self.assertGreaterEqual(ctrl.snapshot().last_successful_sync_at, first_ts)
            ctrl.close_logger()

    def test_async_preflight_fences_cancelled_and_late_competing_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, fake = self._make_controller(Path(tmp))
            self.assertTrue(ctrl.begin_async_preflight())
            self.assertTrue(ctrl.is_preflight_pending())
            self.assertFalse(ctrl.can_close_immediately())

            self.assertFalse(
                ctrl.finish_async_preflight(
                    PreflightResult(ok=True, reason="ok"),
                    cancelled=True,
                )
            )
            self.assertFalse(ctrl.is_preflight_pending())
            self.assertIsNone(fake.started_with)
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPED)
            ctrl.close_logger()

    def test_controller_redacts_secrets_before_history_ui_and_disk(self) -> None:
        ui_lines: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, _ = self._make_controller(Path(tmp))
            ctrl._on_line_logged = ui_lines.append
            self.assertTrue(ctrl.preflight_and_start())
            ctrl.on_backend_started(777)
            ctrl.on_backend_output(b"refresh_token=super_secret_val\n")
            ctrl.close_logger()

            self.assertFalse(any("super_secret_val" in l for l in ctrl.history_lines()))
            self.assertFalse(any("super_secret_val" in l for l in ui_lines))

    def test_finish_async_preflight_does_not_reinvoke_inspector(self) -> None:
        class _CountingInspector(_StubInspector):
            def __init__(self) -> None:
                super().__init__(ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear"))
                self.calls = 0

            def check_competing(self) -> ProcessCheckResult:
                self.calls += 1
                return super().check_competing()

        with tempfile.TemporaryDirectory() as tmp:
            insp = _CountingInspector()
            ctrl, fake = self._make_controller(Path(tmp), inspector=insp)
            self.assertTrue(ctrl.begin_async_preflight())
            self.assertTrue(
                ctrl.finish_async_preflight(PreflightResult(ok=True, reason="ok"))
            )
            self.assertEqual(insp.calls, 0)
            self.assertIsNotNone(fake.started_with)
            ctrl.close_logger()

    def test_microsoft_onedrive_completion_updates_initial_and_subsequent_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, _ = self._make_controller(Path(tmp))
            self.assertTrue(ctrl.preflight_and_start())
            ctrl.on_backend_started(888)

            # Individual file transfer or WebSocket-like lines must NOT establish SYNCED.
            ctrl.on_backend_output(b"Downloading file report.pdf\n")
            ctrl.on_backend_output(b"WebSocket notification received\n")
            self.assertNotEqual(ctrl.snapshot().state, MonitorState.SYNCED)
            self.assertIsNone(ctrl.snapshot().last_successful_sync_at)

            # Misleading/embedded completion must NOT establish SYNCED.
            ctrl.on_backend_output(b"Note: Sync with Microsoft OneDrive is complete\n")
            self.assertIsNone(ctrl.snapshot().last_successful_sync_at)

            # Actual v2.5.12 completion establishes SYNCED and timestamp.
            ctrl.on_backend_output(b"Sync with Microsoft OneDrive is complete\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.SYNCED)
            ts1 = ctrl.snapshot().last_successful_sync_at
            self.assertIsNotNone(ts1)

            # Subsequent reconciliation and completion updates timestamp.
            ctrl.on_backend_output(b"Syncing changes from OneDrive...\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.RECONCILING)
            ctrl.on_backend_output(b"Sync with Microsoft OneDrive is complete\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.SYNCED)
            ts2 = ctrl.snapshot().last_successful_sync_at
            self.assertIsNotNone(ts2)
            assert ts1 is not None and ts2 is not None
            self.assertGreaterEqual(ts2, ts1)
            ctrl.close_logger()


if __name__ == "__main__":
    unittest.main()
