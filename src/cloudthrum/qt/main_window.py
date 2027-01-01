"""Main CloudThrum PyQt6 window with responsive layout, off-thread preflight, and async shutdown."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from cloudthrum.core.controller import MonitorController
from cloudthrum.core.locking import InstanceLock
from cloudthrum.core.profile import PreflightResult
from cloudthrum.core.state import MonitorState, StateSnapshot


class CloudThrumWindow(QWidget):
    """Primary graphical window for CloudThrum G3-A."""

    _preflight_done = pyqtSignal(int, object)

    def __init__(
        self,
        controller: MonitorController,
        instance_lock: InstanceLock | None = None,
        auto_start: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._controller = controller
        self._instance_lock = instance_lock
        self._auto_start = auto_start
        self._close_after_stop = False
        self._closed = False
        self._preflight_generation = 0
        self._preflight_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="cloudthrum-preflight",
        )

        self._preflight_done.connect(self._handle_preflight_done)

        self.setWindowTitle("CloudThrum")
        self.setMinimumSize(420, 320)
        self.resize(660, 520)

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        outer_layout.addWidget(self.scroll_area)

        content = QWidget(self.scroll_area)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(10)

        heading = QLabel("CloudThrum")
        heading.setObjectName("heading")
        heading.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        layout.addWidget(heading)

        subtitle = QLabel(controller.profile.display_name)
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        subtitle.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        layout.addWidget(subtitle)

        self.status_label = QLabel(MonitorState.STOPPED.label)
        self.status_label.setObjectName("status")
        self.status_label.setAccessibleName("Synchronization status")
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
        )
        layout.addWidget(self.status_label)

        self.last_sync_label = QLabel("Last observed successful sync: Not yet observed")
        self.last_sync_label.setObjectName("subtitle")
        self.last_sync_label.setWordWrap(True)
        self.last_sync_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
        )
        layout.addWidget(self.last_sync_label)

        location = QLabel(f"Sync folder: {controller.profile.sync_dir}")
        location.setWordWrap(True)
        location.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        layout.addWidget(location)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)

        self.start_button = QPushButton("Start monitoring")
        self.start_button.setAccessibleName("Start monitoring")
        self.start_button.setAccessibleDescription(
            "Run preflight checks and start OneDrive background monitoring."
        )
        self.start_button.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.start_button.clicked.connect(self.start_monitoring)
        buttons.addWidget(self.start_button)

        self.stop_button = QPushButton("Stop monitoring")
        self.stop_button.setAccessibleName("Stop monitoring")
        self.stop_button.setAccessibleDescription(
            "Gracefully stop the owned OneDrive monitoring process."
        )
        self.stop_button.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_monitoring)
        buttons.addWidget(self.stop_button)

        self.manage_folders_button = QPushButton("Manage folders...")
        self.manage_folders_button.setAccessibleName("Manage folders")
        self.manage_folders_button.setAccessibleDescription(
            "Browse and preview selective folder synchronization rules."
        )
        self.manage_folders_button.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.manage_folders_button.clicked.connect(self.open_folder_manager)
        buttons.addWidget(self.manage_folders_button)

        layout.addLayout(buttons)

        activity_label = QLabel("Synchronization activity")
        activity_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
        )
        layout.addWidget(activity_label)

        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setAccessibleName("Synchronization activity log")
        self.output.document().setMaximumBlockCount(1000)
        min_log_height = max(96, self.fontMetrics().lineSpacing() * 5)
        self.output.setMinimumHeight(min_log_height)
        self.output.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        layout.addWidget(self.output, 1)

        footer = QLabel(
            "Closing CloudThrum stops monitoring. "
            "Host-level automatic startup is not established."
        )
        footer.setWordWrap(True)
        footer.setObjectName("subtitle")
        footer.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        layout.addWidget(footer)

        self.scroll_area.setWidget(content)

        self._autostart_timer = QTimer(self)
        self._autostart_timer.setSingleShot(True)
        self._autostart_timer.timeout.connect(self.start_monitoring)
        if self._auto_start:
            self._autostart_timer.start(0)

    def start_monitoring(self) -> None:
        """Run preflight off the GUI thread with stale-result fencing."""
        if self._closed or self._close_after_stop:
            return
        if not self._controller.begin_async_preflight():
            return

        self._preflight_generation += 1
        generation = self._preflight_generation

        def _worker() -> None:
            try:
                result = self._controller.run_preflight_checks()
            except Exception as exc:
                result = PreflightResult(
                    ok=False,
                    reason=f"Preflight check failed unexpectedly: {exc}",
                )
            self._preflight_done.emit(generation, result)

        self._preflight_executor.submit(_worker)

    def stop_monitoring(self) -> None:
        """Cancel pending preflight/startup or request async backend stop."""
        if self._closed:
            return
        if self._autostart_timer.isActive():
            self._autostart_timer.stop()
        self._preflight_generation += 1
        self._controller.request_stop()

    def _handle_preflight_done(self, generation: int, result: PreflightResult) -> None:
        stale_or_closed = (
            self._closed
            or self._close_after_stop
            or generation != self._preflight_generation
        )
        self._controller.finish_async_preflight(result, cancelled=stale_or_closed)
        if self._close_after_stop and self._controller.can_close_immediately() and not self._closed:
            QTimer.singleShot(0, self.close)

    def append_output_line(self, line: str) -> None:
        """Append a single decoded line to the bounded activity view."""
        if self._closed:
            return
        self.output.appendPlainText(line)

    def apply_state(self, snapshot: StateSnapshot) -> None:
        """Update UI controls and status banner from a StateSnapshot."""
        if self._closed:
            return

        self.status_label.setText(snapshot.state.label)
        if snapshot.state == MonitorState.FAILED:
            severity = "error"
        elif snapshot.state in (MonitorState.DEGRADED, MonitorState.STOPPING):
            severity = "warning"
        else:
            severity = "normal"
        self.status_label.setProperty("severity", severity)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

        if snapshot.last_successful_sync_at is not None:
            ts = snapshot.last_successful_sync_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            self.last_sync_label.setText(f"Last observed successful sync: {ts}")

        is_idle = snapshot.state in (MonitorState.STOPPED, MonitorState.FAILED)
        self.start_button.setEnabled(
            is_idle
            and not self._close_after_stop
            and not self._controller.is_preflight_pending()
        )
        self.stop_button.setEnabled(
            not is_idle and snapshot.state != MonitorState.STOPPING
        )

        if self._close_after_stop and self._controller.can_close_immediately():
            QTimer.singleShot(0, self.close)

    def confirm_stop_on_close(self) -> bool:
        """Prompt user before stopping active synchronization on window close."""
        answer = QMessageBox.question(
            self,
            "CloudThrum — Stop synchronization?",
            "Closing CloudThrum will stop background synchronization. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def open_folder_manager(self) -> None:
        """Open the M2 selective-synchronization preview dialog."""
        from cloudthrum.qt.selective_sync_dialog import SelectiveSyncDialog

        current_rules: tuple[str, ...] = ()
        sync_list = self._controller.profile.config_dir / "sync_list"
        if sync_list.exists() and not sync_list.is_symlink():
            try:
                current_rules = tuple(
                    line.strip()
                    for line in sync_list.read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.strip().startswith("#")
                )
            except OSError:
                current_rules = ()

        dialog = SelectiveSyncDialog(
            discovery_provider=None,
            current_rules=current_rules,
            operational_apply_enabled=False,
            state_dir=self._controller.profile.state_dir,
            parent=self,
        )
        dialog.exec()

    def request_quit(self) -> None:
        """Route controllable quit requests through async stop/close coordination."""
        if self._closed:
            return
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Cancel pending autostart, stop backend asynchronously, retain lock until stopped."""
        if self._autostart_timer.isActive():
            self._autostart_timer.stop()

        if not self._controller.can_close_immediately():
            if self._controller.snapshot().shutdown_pending or self._close_after_stop:
                self.append_output_line(
                    "Monitor is still stopping. Please wait before closing."
                )
                event.ignore()
                return

            if not self.confirm_stop_on_close():
                event.ignore()
                return

            self._close_after_stop = True
            self._preflight_generation += 1
            self._controller.request_stop()
            event.ignore()
            return

        self._closed = True
        self._preflight_generation += 1
        self._preflight_executor.shutdown(wait=False, cancel_futures=True)
        self._controller.close_logger()
        if self._instance_lock is not None:
            self._instance_lock.release()
        event.accept()
        app = QApplication.instance()
        if app is not None:
            app.quit()
