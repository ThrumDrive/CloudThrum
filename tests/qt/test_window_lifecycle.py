"""Qt window lifecycle, async preflight cancellation, and warm-neutral UI tests."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QApplication

from cloudthrum.app import (
    build_duplicate_instance_dialog,
    configure_application_metadata,
)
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


class _SlowInspector:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def check_competing(self) -> ProcessCheckResult:
        self.entered.set()
        self.release.wait(timeout=3.0)
        return ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")


def _pump_until(app: QApplication, predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _prepare_selective_home(home: Path, exe: Path):
    conf = home / ".config" / "onedrive-personal"
    conf.mkdir(parents=True, exist_ok=True)
    sync_dir = home / "OneDrive-Personal"
    (conf / "config").write_text(f'sync_dir = "{sync_dir}"\n', encoding="utf-8")
    (conf / "sync_list").write_text("/Googlebook-Sync-Test/\n!/*\n", encoding="utf-8")
    return default_personal_profile(
        home=home,
        executable_resolver=lambda _n: str(exe),
    )


class WindowLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_effective_high_dpi_rounding_policy_is_passthrough(self) -> None:
        self.assertEqual(
            QGuiApplication.highDpiScaleFactorRoundingPolicy(),
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough,
        )

    def test_warm_neutral_stylesheet_has_no_blue_accents(self) -> None:
        lowered = WARM_NEUTRAL_STYLESHEET.lower()
        self.assertNotIn("blue", lowered)
        self.assertIn("#f3f0eb", lowered)

    def test_autostart_delayed_shutdown_and_repeated_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe = write_fake_onedrive(home, mode="delayed_shutdown")
            profile = _prepare_selective_home(home, exe)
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

            with patch.object(window, "confirm_stop_on_close", return_value=True):
                window.close()
                self.assertTrue(window.isVisible())
                self.assertTrue(ctrl.snapshot().shutdown_pending)
                self.assertTrue(lock.is_acquired)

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

    def test_immediate_close_cancels_pending_autostart_and_guards_callbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe = write_fake_onedrive(home, mode="normal")
            profile = _prepare_selective_home(home, exe)
            lock = InstanceLock(profile.lock_file)
            self.assertTrue(lock.acquire())

            backend = QtBackendProcess()
            ctrl = MonitorController(
                profile=profile,
                process_inspector=_ClearInspector(),
                backend=backend,
            )
            window = CloudThrumWindow(ctrl, instance_lock=lock, auto_start=True)
            window.show()
            # Close immediately before QTimer(0) autostart fires.
            window.close()
            self._app.processEvents()

            self.assertFalse(window.isVisible())
            self.assertFalse(ctrl.is_running())
            self.assertFalse(lock.is_acquired)

            # Guarded callbacks after close must not raise.
            window.append_output_line("late line")
            window.apply_state(ctrl.snapshot())

    def test_startup_cancellation_during_async_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe = write_fake_onedrive(home, mode="normal")
            profile = _prepare_selective_home(home, exe)
            lock = InstanceLock(profile.lock_file)
            self.assertTrue(lock.acquire())

            slow_inspector = _SlowInspector()
            backend = QtBackendProcess()
            win_holder: list[CloudThrumWindow] = []
            ctrl = MonitorController(
                profile=profile,
                process_inspector=slow_inspector,
                backend=backend,
                on_state_changed=lambda s: (
                    win_holder[0].apply_state(s) if win_holder else None
                ),
            )
            window = CloudThrumWindow(ctrl, instance_lock=lock, auto_start=True)
            win_holder.append(window)
            window.show()

            self.assertTrue(
                _pump_until(self._app, lambda: slow_inspector.entered.is_set())
            )
            window.stop_monitoring()
            slow_inspector.release.set()

            self.assertTrue(
                _pump_until(
                    self._app,
                    lambda: not ctrl.is_preflight_pending(),
                )
            )
            self.assertFalse(ctrl.is_running())
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPED)
            window.close()
            self.assertFalse(lock.is_acquired)

    def test_direct_quit_request_defers_exit_until_child_stops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe = write_fake_onedrive(home, mode="delayed_shutdown")
            profile = _prepare_selective_home(home, exe)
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
            with patch.object(window, "confirm_stop_on_close", return_value=True):
                window.request_quit()
                self.assertTrue(window.isVisible())
                self.assertTrue(lock.is_acquired)

            self.assertTrue(_pump_until(self._app, lambda: not window.isVisible()))
            self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPED)
            self.assertFalse(lock.is_acquired)

    def test_microsoft_onedrive_completion_updates_last_sync_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe = write_fake_onedrive(home, mode="microsoft_reconcile")
            profile = _prepare_selective_home(home, exe)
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
            try:
                self.assertIn("Not yet observed", window.last_sync_label.text())

                self.assertTrue(
                    _pump_until(
                        self._app,
                        lambda: ctrl.snapshot().state == MonitorState.SYNCED,
                    )
                )
                first_ts = ctrl.snapshot().last_successful_sync_at
                self.assertIsNotNone(first_ts)
                self.assertNotIn("Not yet observed", window.last_sync_label.text())

                # Wait for subsequent reconciliation completion to update timestamp.
                self.assertTrue(
                    _pump_until(
                        self._app,
                        lambda: (
                            ctrl.snapshot().state == MonitorState.SYNCED
                            and ctrl.snapshot().last_successful_sync_at is not None
                            and ctrl.snapshot().last_successful_sync_at > first_ts
                        ),
                    )
                )
                second_ts = ctrl.snapshot().last_successful_sync_at
                assert first_ts is not None and second_ts is not None
                self.assertGreater(second_ts, first_ts)
                self.assertIn(
                    second_ts.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                    window.last_sync_label.text(),
                )

                with patch.object(window, "confirm_stop_on_close", return_value=True):
                    window.close()
                self.assertTrue(_pump_until(self._app, lambda: not window.isVisible()))
                self.assertEqual(ctrl.snapshot().state, MonitorState.STOPPED)
                self.assertFalse(backend.is_running())
                self.assertFalse(lock.is_acquired)
            finally:
                if backend.is_running():
                    ctrl.request_stop()
                    _pump_until(self._app, lambda: not backend.is_running(), timeout_s=3.0)
                if window.isVisible():
                    with patch.object(window, "confirm_stop_on_close", return_value=True):
                        window.close()
                        _pump_until(self._app, lambda: not window.isVisible(), timeout_s=2.0)
                lock.release()

    def test_application_metadata_and_duplicate_dialog_branding(self) -> None:
        configure_application_metadata(self._app)
        self.assertEqual(self._app.applicationName(), "CloudThrum")
        self.assertEqual(self._app.applicationDisplayName(), "CloudThrum")
        self.assertEqual(self._app.desktopFileName(), "cloudthrum")

        dialog = build_duplicate_instance_dialog()
        self.assertIn("CloudThrum", dialog.windowTitle())
        self.assertNotIn("OneDrive Manager", dialog.windowTitle())
        self.assertIn("CloudThrum", dialog.text())

    def test_constrained_window_geometry_preserves_usable_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            exe = write_fake_onedrive(home, mode="normal")
            profile = _prepare_selective_home(home, exe)
            ctrl = MonitorController(
                profile=profile,
                process_inspector=_ClearInspector(),
                backend=QtBackendProcess(),
            )
            window = CloudThrumWindow(ctrl, auto_start=False)
            try:
                window.show()
                window.resize(420, 320)
                self._app.processEvents()

                self.assertGreater(window.status_label.height(), 16)
                self.assertGreater(window.start_button.height(), 16)
                self.assertGreater(window.stop_button.height(), 16)
                self.assertGreaterEqual(window.output.height(), 96)

                window.resize(800, 600)
                self._app.processEvents()
                expanded_log_height = window.output.height()
                self.assertGreater(expanded_log_height, 150)
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()
