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
from cloudthrum.core.profile import default_personal_profile
from cloudthrum.core.state import ExitKind, MonitorState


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
    ) -> tuple[MonitorController, _FakeBackend]:
        conf = tmp_dir / ".config" / "onedrive-personal"
        conf.mkdir(parents=True, exist_ok=True)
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

            # Unknown output must NOT establish SYNCED.
            ctrl.on_backend_output(b"Some completely unrecognized line\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.BACKEND_RUNNING)
            self.assertIsNone(ctrl.snapshot().last_successful_sync_at)

            # Misleading error line mentioning sync complete must NOT establish SYNCED.
            ctrl.on_backend_output(b"ERROR: Sync with OneDrive is complete (not really)\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.DEGRADED)
            self.assertIsNone(ctrl.snapshot().last_successful_sync_at)

            ctrl.on_backend_output(b"Initializing the OneDrive API...\n")
            ctrl.on_backend_output(b"Syncing changes from OneDrive...\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.INITIAL_RECONCILIATION)

            ctrl.on_backend_output(b"Sync with OneDrive is complete\n")
            self.assertEqual(ctrl.snapshot().state, MonitorState.SYNCED)
            self.assertIsNotNone(ctrl.snapshot().last_successful_sync_at)

            ctrl.request_stop()
            ctrl.request_stop()  # Repeated stop is idempotent.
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

            # Unexpected exit even with exit_code=0.
            fake.mark_exited()
            ctrl.on_backend_finished(exit_code=0, crashed=False)
            self.assertEqual(ctrl.snapshot().state, MonitorState.FAILED)
            self.assertEqual(ctrl.snapshot().exit_kind, ExitKind.UNEXPECTED)

            # Crash exit.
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


if __name__ == "__main__":
    unittest.main()
