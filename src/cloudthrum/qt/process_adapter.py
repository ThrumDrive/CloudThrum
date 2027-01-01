"""QProcess-backed implementation of BackendProcess."""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import QObject, QProcess


class QtBackendProcess(QObject):
    """Wraps QProcess with merged channels and explicit argv (no shell)."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._process = QProcess(self)
        self._process.setProcessChannelMode(
            QProcess.ProcessChannelMode.MergedChannels
        )
        self._on_started: Callable[[int | None], None] | None = None
        self._on_output: Callable[[bytes], None] | None = None
        self._on_finished: Callable[[int, bool], None] | None = None
        self._on_error: Callable[[str], None] | None = None

        self._process.started.connect(self._handle_started)
        self._process.readyReadStandardOutput.connect(self._handle_output)
        self._process.finished.connect(self._handle_finished)
        self._process.errorOccurred.connect(self._handle_error)

    def bind_callbacks(
        self,
        on_started: Callable[[int | None], None],
        on_output: Callable[[bytes], None],
        on_finished: Callable[[int, bool], None],
        on_error: Callable[[str], None],
    ) -> None:
        """Bind controller callbacks to QProcess signals."""
        self._on_started = on_started
        self._on_output = on_output
        self._on_finished = on_finished
        self._on_error = on_error

    def start(self, executable: str, args: list[str]) -> None:
        """Launch executable with explicit argv and no shell."""
        self._process.start(executable, args)

    def terminate(self) -> None:
        """Send asynchronous terminate signal to the owned QProcess."""
        if self.is_running():
            self._process.terminate()

    def is_running(self) -> bool:
        """Return True while QProcess is Starting or Running."""
        return self._process.state() != QProcess.ProcessState.NotRunning

    def pid(self) -> int | None:
        """Return the OS PID if running, otherwise None."""
        process_id = int(self._process.processId())
        return process_id if process_id > 0 else None

    def _handle_started(self) -> None:
        if self._on_started is not None:
            self._on_started(self.pid())

    def _handle_output(self) -> None:
        data = bytes(self._process.readAllStandardOutput())
        if data and self._on_output is not None:
            self._on_output(data)

    def _handle_finished(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        self._handle_output()
        crashed = exit_status == QProcess.ExitStatus.CrashExit
        if self._on_finished is not None:
            self._on_finished(exit_code, crashed)

    def _handle_error(self, error: QProcess.ProcessError) -> None:
        if self._on_error is not None:
            self._on_error(f"{error.name}: {self._process.errorString()}")
