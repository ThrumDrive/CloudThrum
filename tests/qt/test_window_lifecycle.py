"""Qt window lifecycle, duplicate lock, and warm-neutral UI tests."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication

from cloudthrum.core.controller import MonitorController
from cloudthrum.core.locking import InstanceLock
from cloudthrum.core.process_check import ProcessCheckResult, ProcessCheckStatus
from cloudthrum.core.profile import default_personal_profile
from cloudthrum.core.state import MonitorState
from cloudthrum.qt.main_window import CloudThrumWindow
from cloudthrum.qt.process_adapter import QtBackendProcess
from cloudthrum.qt.theme import WARM_NEUTRAL_STYLESHEET
from tests.qt.fake_backend import write_fake_onedrive


class _ClearInspector:
    def check_competing(self) -> ProcessCheckResult:
        return ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")


def _pump_until(app: QApplication, predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class WindowLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_warm_neutral_stylesheet_has_no_blue_accents(self) -> None:
        lowered = WARM_NEUTRAL_STYLESHEET.lower()
        self.assertNotIn("blue", lowered)
        self.assertIn("#f3f0eb", lowered)

    def test_autostart_delayed_shutdown_and_repeated_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".config" / "onedrive-personal").mkdir(parents=True)
            exe = write_fake_onedrive(home, mode="delayed_shutdown")
            profile = default_personal_profile(
                home=home,
                executable_resolver=lambda _n: str(exe),
            )
            lock = InstanceLock(profile.lock_file)
            self.assertTrue(lock.acquire())

            backend = QtBackendProcess()
            win_holder: list[CloudThrumWindow] = []
            ctrl = MonitorController(
                profile=profile,
                process_inspector=_ClearInspector(),
                backend=backend,
                on_state_changed=lambda s: (
                    win_holder[0].apply_state(s) if win_holder else None
                ),
                on_line_logged=lambda l: (
                    win_holder[0].append_output_line(l) if win_holder else None
                ),
            )
            backend.bind_callbacks(
                on_started=ctrl.on_backend_started,
                on_output=ctrl.on_backend_output,
                on_finished=ctrl.on_backend_finished,
                on_error=ctrl.on_backend_error,
            )
            window = CloudThrumWindow(ctrl, instance_lock=lock, auto_start=True)
            win_holder.append(window)
            window.show()

            self.assertTrue(
                _pump_until(
                    self._app,
                    lambda: ctrl.snapshot().state == MonitorState.SYNCED,
                )
            )

            # Confirm close: window must remain alive while delayed shutdown is pending.
            with patch.object(window, "confirm_stop_on_close", return_value=True):
                window.close()
                self.assertTrue(window.isVisible())
                self.assertTrue(ctrl.snapshot().shutdown_pending)

                # Repeated close during pending shutdown must be ignored safely.
                window.close()
                self.assertTrue(window.isVisible())

            self.assertTrue(
                _pump_until(
                    self._app,
                    lambda: not window.isVisible(),
                )
            )
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPED)
            self.assertFalse(lock.is_acquired)


if __name__ == "__main__":
    unittest.main()
