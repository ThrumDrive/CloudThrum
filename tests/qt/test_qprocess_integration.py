"""Real QProcess integration tests using synthetic fake subprocesses."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, Qt
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QApplication

from cloudthrum.core.controller import MonitorController
from cloudthrum.core.process_check import ProcessCheckResult, ProcessCheckStatus
from cloudthrum.core.profile import default_personal_profile
from cloudthrum.core.state import ExitKind, MonitorState
from cloudthrum.qt.process_adapter import QtBackendProcess
from tests.qt.fake_backend import write_fake_onedrive


class _ClearInspector:
    def check_competing(self) -> ProcessCheckResult:
        return ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")


def _pump_until(app: QCoreApplication, predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class QProcessIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if QApplication.instance() is None:
            QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
            )
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def _build(self, home: Path, exe: Path) -> MonitorController:
        conf = home / ".config" / "onedrive-personal"
        conf.mkdir(parents=True, exist_ok=True)
        sync_dir = home / "OneDrive-Personal"
        (conf / "config").write_text(f'sync_dir = "{sync_dir}"\n', encoding="utf-8")
        (conf / "sync_list").write_text("/Googlebook-Sync-Test/\n!/*\n", encoding="utf-8")

        profile = default_personal_profile(
            home=home,
            executable_resolver=lambda _n: str(exe),
        )
        backend = QtBackendProcess()
        ctrl = MonitorController(
            profile=profile,
            process_inspector=_ClearInspector(),
            backend=backend,
        )
        backend.bind_callbacks(
            on_started=ctrl.on_backend_started,
            on_output=ctrl.on_backend_output,
            on_finished=ctrl.on_backend_finished,
            on_error=ctrl.on_backend_error,
        )
        return ctrl

    def test_qprocess_normal_sync_and_graceful_terminate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe = write_fake_onedrive(home, mode="normal")
            ctrl = self._build(home, exe)

            self.assertTrue(ctrl.preflight_and_start())
            self.assertTrue(
                _pump_until(
                    self._app,
                    lambda: ctrl.snapshot().state == MonitorState.SYNCED,
                )
            )
            ctrl.request_stop()
            self.assertTrue(
                _pump_until(
                    self._app,
                    lambda: ctrl.snapshot().state == MonitorState.STOPPED,
                )
            )
            self.assertEqual(ctrl.snapshot().exit_kind, ExitKind.NORMAL)
            ctrl.close_logger()

    def test_qprocess_unexpected_exit_and_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe_unexp = write_fake_onedrive(home, mode="unexpected_exit")
            ctrl = self._build(home, exe_unexp)
            self.assertTrue(ctrl.preflight_and_start())
            self.assertTrue(
                _pump_until(
                    self._app,
                    lambda: ctrl.snapshot().state == MonitorState.FAILED,
                )
            )
            self.assertEqual(ctrl.snapshot().exit_kind, ExitKind.UNEXPECTED)
            ctrl.close_logger()

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe_crash = write_fake_onedrive(home, mode="crash")
            ctrl2 = self._build(home, exe_crash)
            self.assertTrue(ctrl2.preflight_and_start())
            self.assertTrue(
                _pump_until(
                    self._app,
                    lambda: ctrl2.snapshot().state == MonitorState.FAILED,
                )
            )
            self.assertEqual(ctrl2.snapshot().exit_kind, ExitKind.CRASH)
            ctrl2.close_logger()


if __name__ == "__main__":
    unittest.main()
