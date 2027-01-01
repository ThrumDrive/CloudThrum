"""Import-safe application entry point for CloudThrum."""

from __future__ import annotations

import sys

from cloudthrum.core.controller import MonitorController
from cloudthrum.core.locking import InstanceLock, LockAcquisitionError
from cloudthrum.core.process_check import PgrepProcessInspector
from cloudthrum.core.profile import ProfileConfig, default_personal_profile


def configure_application_metadata(app) -> None:
    """Set CloudThrum-owned Qt application metadata consistently."""
    app.setApplicationName("CloudThrum")
    app.setApplicationDisplayName("CloudThrum")
    app.setOrganizationName("ThrumDrive")
    app.setDesktopFileName("cloudthrum")


def build_duplicate_instance_dialog(parent=None):
    """Build the branded duplicate-instance warning dialog."""
    from PyQt6.QtWidgets import QMessageBox

    dialog = QMessageBox(parent)
    dialog.setIcon(QMessageBox.Icon.Warning)
    dialog.setWindowTitle("CloudThrum — Already Running")
    dialog.setText("Another CloudThrum instance is already active for this user.")
    dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
    return dialog


def build_application(
    argv: list[str] | None = None,
    profile: ProfileConfig | None = None,
    auto_start: bool = True,
):
    """Construct QApplication, acquire InstanceLock, and build CloudThrumWindow."""
    from PyQt6.QtWidgets import QApplication, QMessageBox

    from cloudthrum.qt.main_window import CloudThrumWindow
    from cloudthrum.qt.process_adapter import QtBackendProcess
    from cloudthrum.qt.theme import WARM_NEUTRAL_STYLESHEET

    qt_args = argv if argv is not None else sys.argv
    app = QApplication(qt_args)
    configure_application_metadata(app)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(WARM_NEUTRAL_STYLESHEET)

    active_profile = profile if profile is not None else default_personal_profile()
    lock = InstanceLock(active_profile.lock_file)

    try:
        acquired = lock.acquire()
    except LockAcquisitionError as exc:
        QMessageBox.critical(None, "CloudThrum", str(exc))
        return app, None, lock, 1

    if not acquired:
        build_duplicate_instance_dialog().exec()
        return app, None, lock, 1

    backend = QtBackendProcess()
    inspector = PgrepProcessInspector()
    window_holder: list[CloudThrumWindow] = []

    controller = MonitorController(
        profile=active_profile,
        process_inspector=inspector,
        backend=backend,
        on_state_changed=lambda snap: (
            window_holder[0].apply_state(snap) if window_holder else None
        ),
        on_line_logged=lambda line: (
            window_holder[0].append_output_line(line) if window_holder else None
        ),
    )
    backend.bind_callbacks(
        on_started=controller.on_backend_started,
        on_output=controller.on_backend_output,
        on_finished=controller.on_backend_finished,
        on_error=controller.on_backend_error,
    )

    window = CloudThrumWindow(
        controller=controller,
        instance_lock=lock,
        auto_start=auto_start,
    )
    window_holder.append(window)

    def _on_about_to_quit() -> None:
        # aboutToQuit cannot defer event loop exit; only perform final cleanup if idle.
        controller.close_logger()
        if controller.can_close_immediately():
            lock.release()

    app.aboutToQuit.connect(_on_about_to_quit)
    return app, window, lock, 0


def main(argv: list[str] | None = None) -> int:
    """Launch CloudThrum GUI safely."""
    app, window, lock, status = build_application(argv=argv)
    if status != 0 or window is None:
        lock.release()
        return status
    window.show()
    try:
        return int(app.exec())
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
