"""Main CloudThrum PyQt6 window with asynchronous graceful shutdown."""

from __future__ import annotations

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from cloudthrum.core.controller import MonitorController
from cloudthrum.core.locking import InstanceLock
from cloudthrum.core.state import MonitorState, StateSnapshot


class CloudThrumWindow(QWidget):
    """Primary graphical window for CloudThrum G3-A."""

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

        self.setWindowTitle("CloudThrum")
        self.setMinimumSize(460, 360)
        self.resize(660, 480)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        heading = QLabel("CloudThrum")
        heading.setObjectName("heading")
        layout.addWidget(heading)

        subtitle = QLabel(controller.profile.display_name)
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        self.status_label = QLabel(MonitorState.STOPPED.label)
        self.status_label.setObjectName("status")
        self.status_label.setAccessibleName("Synchronization status")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.last_sync_label = QLabel("Last observed successful sync: Not yet observed")
        self.last_sync_label.setObjectName("subtitle")
        self.last_sync_label.setWordWrap(True)
        layout.addWidget(self.last_sync_label)

        location = QLabel(f"Sync folder: {controller.profile.sync_dir}")
        location.setWordWrap(True)
        layout.addWidget(location)

        buttons = QHBoxLayout()

        self.start_button = QPushButton("Start monitoring")
        self.start_button.setAccessibleName("Start monitoring")
        self.start_button.setAccessibleDescription(
            "Run preflight checks and start OneDrive background monitoring."
        )
        self.start_button.clicked.connect(self._controller.preflight_and_start)
        buttons.addWidget(self.start_button)

        self.stop_button = QPushButton("Stop monitoring")
        self.stop_button.setAccessibleName("Stop monitoring")
        self.stop_button.setAccessibleDescription(
            "Gracefully stop the owned OneDrive monitoring process."
        )
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._controller.request_stop)
        buttons.addWidget(self.stop_button)

        layout.addLayout(buttons)

        activity_label = QLabel("Synchronization activity")
        layout.addWidget(activity_label)

        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setAccessibleName("Synchronization activity log")
        self.output.document().setMaximumBlockCount(1000)
        layout.addWidget(self.output, 1)

        footer = QLabel(
            "Closing CloudThrum stops monitoring. "
            "Host-level automatic startup is not established."
        )
        footer.setWordWrap(True)
        footer.setObjectName("subtitle")
        layout.addWidget(footer)

        if self._auto_start:
            QTimer.singleShot(0, self._controller.preflight_and_start)

    def append_output_line(self, line: str) -> None:
        """Append a single decoded line to the bounded activity view."""
        self.output.appendPlainText(line)

    def apply_state(self, snapshot: StateSnapshot) -> None:
        """Update UI controls and status banner from a StateSnapshot."""
        self.status_label.setText(snapshot.state.label)
        if snapshot.state in (MonitorState.FAILED,):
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
        self.start_button.setEnabled(is_idle and not self._close_after_stop)
        self.stop_button.setEnabled(
            not is_idle and snapshot.state != MonitorState.STOPPING
        )

        if self._close_after_stop and self._controller.can_close_immediately():
            QTimer.singleShot(0, self.close)

    def confirm_stop_on_close(self) -> bool:
        """Prompt user before stopping active synchronization on window close."""
        answer = QMessageBox.question(
            self,
            "Stop synchronization?",
            "Closing CloudThrum will stop background synchronization. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def closeEvent(self, event: QCloseEvent) -> None:
        """Asynchronously stop owned backend without blocking the GUI thread."""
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
            self._controller.request_stop()
            event.ignore()
            return

        self._controller.close_logger()
        if self._instance_lock is not None:
            self._instance_lock.release()
        event.accept()
