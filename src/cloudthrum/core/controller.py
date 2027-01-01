"""Application controller with shared monitor/transaction exclusion."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from cloudthrum.core.decoding import DecodedRecord, IncrementalLineDecoder
from cloudthrum.core.history import BoundedLineBuffer
from cloudthrum.core.locking import InstanceLock, LockAcquisitionError
from cloudthrum.core.logging_utils import PrivateRotatingLogger, sanitize_log_line
from cloudthrum.core.process_check import ProcessInspector
from cloudthrum.core.profile import PreflightResult, ProfileConfig, validate_profile_preflight
from cloudthrum.core.state import ExitKind, MonitorState, StateSnapshot, SyncStateMachine


class BackendProcess(Protocol):
    """Injectable subprocess interface implemented by QtBackendProcess or fakes."""

    def start(self, executable: str, args: list[str]) -> None:
        """Start the backend process with explicit argv and no shell."""

    def terminate(self) -> None:
        """Send an asynchronous graceful termination signal to the owned process."""

    def is_running(self) -> bool:
        """Return True if the owned process is currently starting or running."""

    def pid(self) -> int | None:
        """Return the OS process ID if running, otherwise None."""


class MonitorController:
    """Coordinates lifecycle, shared op exclusion, decoding, state, and logging."""

    def __init__(
        self,
        profile: ProfileConfig,
        process_inspector: ProcessInspector,
        backend: BackendProcess,
        logger: PrivateRotatingLogger | None = None,
        history: BoundedLineBuffer | None = None,
        on_state_changed: Callable[[StateSnapshot], None] | None = None,
        on_line_logged: Callable[[str], None] | None = None,
    ) -> None:
        self.profile = profile
        self._inspector = process_inspector
        self._backend = backend
        self._logger = (
            logger
            if logger is not None
            else PrivateRotatingLogger(
                profile.log_file,
                on_error=self._handle_log_error,
            )
        )
        self._history = (
            history if history is not None else BoundedLineBuffer(max_lines=1000)
        )
        self._state_machine = SyncStateMachine()
        self._decoder = IncrementalLineDecoder()
        self._on_state_changed = on_state_changed
        self._on_line_logged = on_line_logged
        self._preflight_pending = False
        self._op_lock = InstanceLock(profile.state_dir / "cloudthrum-profile-op.lock")

    def snapshot(self) -> StateSnapshot:
        """Return the current monitor state snapshot."""
        return self._state_machine.snapshot()

    def history_lines(self) -> list[str]:
        """Return bounded diagnostic lines."""
        return self._history.lines()

    def is_running(self) -> bool:
        """Return True if the owned backend process is active."""
        return self._backend.is_running()

    def is_preflight_pending(self) -> bool:
        """Return True while an asynchronous preflight check is in progress."""
        return self._preflight_pending

    def can_close_immediately(self) -> bool:
        """Return True only when no owned backend, preflight, or shutdown is active."""
        snap = self._state_machine.snapshot()
        return (
            not self._backend.is_running()
            and not self._preflight_pending
            and not snap.shutdown_pending
        )

    def _has_unresolved_transaction(self) -> bool:
        tx_file = self.profile.state_dir / "tx-state.json"
        return tx_file.exists() or tx_file.is_symlink()

    def _acquire_op_lock_or_fail(self) -> str | None:
        try:
            if not self._op_lock.acquire():
                return (
                    "Another CloudThrum operation (configuration transaction or "
                    "monitor) holds the profile exclusion lock."
                )
        except LockAcquisitionError as exc:
            return f"Unable to acquire profile exclusion lock: {exc}"
        if self._has_unresolved_transaction():
            self._op_lock.release()
            return (
                "An unresolved configuration transaction exists; recover it "
                "before starting synchronization."
            )
        return None

    def run_preflight_checks(self) -> PreflightResult:
        """Run read-only preflight validation (safe to call from a worker thread)."""
        return validate_profile_preflight(self.profile, self._inspector)

    def begin_async_preflight(self) -> bool:
        """Acquire shared op lock and transition into STARTING for async preflight."""
        if self._backend.is_running() or self._preflight_pending:
            return False
        snap = self._state_machine.snapshot()
        if snap.state in (MonitorState.STARTING, MonitorState.STOPPING):
            return False

        lock_err = self._acquire_op_lock_or_fail()
        if lock_err is not None:
            self._state_machine.on_start_failed(lock_err)
            self._emit_line(lock_err)
            self._notify_state()
            return False

        self._preflight_pending = True
        self._decoder = IncrementalLineDecoder()
        self._state_machine.on_start_requested()
        self._notify_state()
        return True

    def finish_async_preflight(self, preflight: PreflightResult, cancelled: bool = False) -> bool:
        """Complete async preflight on the GUI thread; fence stale/cancelled results."""
        self._preflight_pending = False
        snap = self._state_machine.snapshot()

        if cancelled or snap.shutdown_pending or snap.state == MonitorState.STOPPING:
            self._state_machine.on_stop_requested()
            self._state_machine.on_process_finished(exit_code=0, crashed=False)
            self._op_lock.release()
            self._emit_line("Startup cancelled before backend launch.")
            self._notify_state()
            return False

        if not preflight.ok:
            self._state_machine.on_start_failed(preflight.reason)
            self._op_lock.release()
            self._emit_line(preflight.reason)
            self._notify_state()
            return False

        if self._has_unresolved_transaction():
            reason = (
                "An unresolved configuration transaction exists; recover it "
                "before starting synchronization."
            )
            self._state_machine.on_start_failed(reason)
            self._op_lock.release()
            self._emit_line(reason)
            self._notify_state()
            return False

        cfg_file = self.profile.config_dir / "config"
        sl_file = self.profile.config_dir / "sync_list"
        if (
            not cfg_file.exists()
            or cfg_file.is_symlink()
            or not sl_file.exists()
            or sl_file.is_symlink()
        ):
            reason = "Profile configuration files changed or became unsafe during preflight."
            self._state_machine.on_start_failed(reason)
            self._op_lock.release()
            self._emit_line(reason)
            self._notify_state()
            return False

        return self._launch_backend()

    def preflight_and_start(self) -> bool:
        """Synchronously acquire shared op lock, validate profile, and start monitoring."""
        if self._backend.is_running() or self._preflight_pending:
            return False

        snap = self._state_machine.snapshot()
        if snap.state in (MonitorState.STARTING, MonitorState.STOPPING):
            return False

        lock_err = self._acquire_op_lock_or_fail()
        if lock_err is not None:
            self._state_machine.on_start_failed(lock_err)
            self._emit_line(lock_err)
            self._notify_state()
            return False

        preflight = validate_profile_preflight(self.profile, self._inspector)
        if not preflight.ok:
            self._state_machine.on_start_failed(preflight.reason)
            self._op_lock.release()
            self._emit_line(preflight.reason)
            self._notify_state()
            return False

        self._decoder = IncrementalLineDecoder()
        self._state_machine.on_start_requested()
        self._notify_state()
        return self._launch_backend()

    def _launch_backend(self) -> bool:
        executable = self.profile.backend_executable
        assert executable is not None
        args = [
            f"--confdir={self.profile.config_dir}",
            "--monitor",
        ]
        try:
            self._backend.start(executable, args)
        except Exception as exc:
            reason = f"Failed to launch backend process: {exc}"
            self._state_machine.on_start_failed(reason)
            self._op_lock.release()
            self._emit_line(reason)
            self._notify_state()
            return False
        return True

    def request_stop(self) -> None:
        """Request asynchronous graceful termination of the owned backend process."""
        snap = self._state_machine.snapshot()
        if snap.state in (MonitorState.STOPPED, MonitorState.FAILED):
            return

        already_stopping = snap.shutdown_pending
        self._state_machine.on_stop_requested()
        if not already_stopping:
            self._emit_line("Graceful shutdown requested.")
        self._notify_state()

        if self._backend.is_running():
            self._backend.terminate()

    def on_backend_started(self, pid: int | None) -> None:
        """Handle backend startup notification."""
        self._state_machine.on_process_started()
        pid_text = str(pid) if pid is not None else "unknown"
        self._emit_line(f"Monitor process started (PID {pid_text}).")
        if self._state_machine.snapshot().shutdown_pending and self._backend.is_running():
            self._backend.terminate()
        self._notify_state()

    def on_backend_output(self, chunk: bytes) -> None:
        """Decode incremental UTF-8 output and update state conservatively."""
        records = self._decoder.feed_records(chunk)
        self._process_decoded_records(records)

    def on_backend_error(self, message: str) -> None:
        """Handle backend process launch/runtime error notifications."""
        self._emit_line(f"Process error: {message}")
        if not self._backend.is_running():
            snap = self._state_machine.snapshot()
            if snap.state in (MonitorState.STARTING, MonitorState.STOPPING):
                self._state_machine.on_start_failed(message)
                self._op_lock.release()
        self._notify_state()

    def on_backend_finished(self, exit_code: int, crashed: bool) -> None:
        """Flush buffered output, classify exit, release shared op lock, and update state."""
        tail_records = self._decoder.flush_records()
        self._process_decoded_records(tail_records)

        self._state_machine.on_process_finished(exit_code=exit_code, crashed=crashed)
        self._op_lock.release()
        snap = self._state_machine.snapshot()
        if snap.exit_kind == ExitKind.NORMAL:
            self._emit_line(f"Monitor exited cleanly (code {exit_code}).")
        elif snap.exit_kind == ExitKind.CRASH:
            self._emit_line(f"Monitor crashed (code {exit_code}).")
        else:
            self._emit_line(f"Monitor exited unexpectedly (code {exit_code}).")

        self._notify_state()

    def close_logger(self) -> None:
        """Flush and close the rotating logger without raising."""
        self._logger.close()

    def _process_decoded_records(self, records: list[DecodedRecord]) -> None:
        if not records:
            return
        prev_snapshot = self._state_machine.snapshot()
        for record in records:
            self._emit_line(record.text)
            self._state_machine.interpret_output_line(
                record.text,
                truncated=record.truncated,
            )
        if self._state_machine.snapshot() != prev_snapshot:
            self._notify_state()

    def _emit_line(self, line: str) -> None:
        sanitized = sanitize_log_line(line.rstrip("\r\n"))
        self._history.append(sanitized)
        self._logger.write_line(sanitized)
        if self._on_line_logged is not None:
            self._on_line_logged(sanitized)

    def _handle_log_error(self, message: str) -> None:
        self._history.append(message)
        if self._on_line_logged is not None:
            self._on_line_logged(message)

    def _notify_state(self) -> None:
        if self._on_state_changed is not None:
            self._on_state_changed(self._state_machine.snapshot())
