import sys
import shutil
from pathlib import Path

from PyQt6.QtCore import QProcess, Qt
from PyQt6.QtWidgets import (
    QApplication,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QPlainTextEdit,
    QMessageBox,
)

HOME = Path.home()
CONF = HOME / ".config/onedrive-personal"
SYNC = HOME / "OneDrive-Personal"
STATE = HOME / ".local/state/onedrive-personal"
STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
LOG = STATE / "manager-g1.log"
ONEDRIVE = shutil.which("onedrive")


class Manager(QWidget):
    def __init__(self):
        super().__init__()

        self.setWindowTitle("OneDrive Manager")
        self.resize(640, 460)

        self.process = QProcess(self)
        self.process.setProcessChannelMode(
            QProcess.ProcessChannelMode.MergedChannels
        )

        self.process.readyReadStandardOutput.connect(
            self.read_output
        )
        self.process.started.connect(self.started)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.failed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        heading = QLabel("OneDrive Manager")
        heading.setObjectName("heading")
        layout.addWidget(heading)

        subtitle = QLabel(
            "Personal account | Selective synchronization"
        )
        subtitle.setObjectName("subtitle")
        layout.addWidget(subtitle)

        self.status = QLabel("Synchronization stopped")
        self.status.setObjectName("status")
        layout.addWidget(self.status)

        location = QLabel(str(SYNC))
        location.setWordWrap(True)
        layout.addWidget(location)

        buttons = QHBoxLayout()

        self.start_button = QPushButton("Start monitoring")
        self.start_button.clicked.connect(self.start)
        buttons.addWidget(self.start_button)

        self.stop_button = QPushButton("Stop monitoring")
        self.stop_button.clicked.connect(self.stop)
        self.stop_button.setEnabled(False)
        buttons.addWidget(self.stop_button)

        layout.addLayout(buttons)

        layout.addWidget(QLabel("Synchronization activity"))

        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.document().setMaximumBlockCount(1000)
        layout.addWidget(self.output, 1)

        footer = QLabel(
            "G1 prototype | Keep this application open "
            "to maintain synchronization."
        )
        footer.setWordWrap(True)
        footer.setObjectName("subtitle")
        layout.addWidget(footer)

    def append(self, text):
        self.output.appendPlainText(text.rstrip())
        with LOG.open("a", encoding="utf-8") as log:
            log.write(text.rstrip() + "\n")

    def start(self):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return

        if not ONEDRIVE or not CONF.is_dir():
            self.append("Required OneDrive configuration unavailable.")
            return

        import subprocess

        check = subprocess.run(
            ["pgrep", "-x", "onedrive"],
            capture_output=True,
            text=True,
        )

        if check.returncode != 1:
            self.append(
                "Cannot establish that no other OneDrive "
                "process is running. Start blocked."
            )
            return

        self.status.setText("Starting synchronization...")
        self.start_button.setEnabled(False)

        self.process.start(
            ONEDRIVE,
            [
                f"--confdir={CONF}",
                "--monitor",
            ],
        )

    def started(self):
        self.status.setText("Monitor running")
        self.stop_button.setEnabled(True)
        self.append(
            f"Monitor process started: {self.process.processId()}"
        )

    def read_output(self):
        data = bytes(
            self.process.readAllStandardOutput()
        ).decode("utf-8", errors="replace")

        if data:
            self.append(data)

    def stop(self):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            self.status.setText("Stopping synchronization...")
            self.stop_button.setEnabled(False)
            self.process.terminate()

    def finished(self, code, exit_status):
        self.read_output()
        self.status.setText("Synchronization stopped")
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.append(f"Monitor exited: code {code}")

    def failed(self, error):
        self.append(f"Process error: {error}")
        if self.process.state() == QProcess.ProcessState.NotRunning:
            self.status.setText("Monitor unavailable")
            self.start_button.setEnabled(True)
            self.stop_button.setEnabled(False)

    def closeEvent(self, event):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            answer = QMessageBox.question(
                self,
                "Stop synchronization?",
                "Closing OneDrive Manager will stop "
                "background synchronization. Continue?",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )

            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return

            self.process.terminate()

            if not self.process.waitForFinished(5000):
                self.append(
                    "Monitor is still stopping. "
                    "Please wait before closing."
                )
                event.ignore()
                return

        event.accept()


app = QApplication(sys.argv)
app.setApplicationName("OneDrive Manager")

app.setStyleSheet("""
QWidget {
    background: #f3f0eb;
    color: #302e29;
    font-size: 13px;
}
QLabel#heading {
    font-size: 24px;
    font-weight: 600;
}
QLabel#subtitle {
    color: #726c63;
}
QLabel#status {
    background: #e3e8dc;
    border: 1px solid #b8c1ad;
    border-radius: 6px;
    padding: 12px;
    font-weight: 600;
}
QPushButton {
    background: #ded8ce;
    border: 1px solid #bcb4a7;
    border-radius: 6px;
    padding: 9px;
}
QPushButton:hover {
    background: #cec7ba;
}
QPushButton:disabled {
    color: #99938a;
}
QPlainTextEdit {
    background: #faf8f4;
    border: 1px solid #c8c0b4;
    border-radius: 6px;
    padding: 8px;
    font-family: monospace;
    font-size: 11px;
    selection-background-color: #d1c7b5;
    selection-color: #302e29;
}
""")

window = Manager()
window.show()

sys.exit(app.exec())
