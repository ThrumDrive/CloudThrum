"""Synchronization state machine and conservative output interpretation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum


class MonitorState(Enum):
    """Distinct operational states of the CloudThrum monitor."""

    STOPPED = "stopped"
    STARTING = "starting"
    BACKEND_RUNNING = "backend_running"
    MONITORING_INITIALIZED = "monitoring_initialized"
    INITIAL_RECONCILIATION = "initial_reconciliation"
    SYNCED = "synced"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    FAILED = "failed"

    @property
    def label(self) -> str:
        """Human-readable status banner text."""
        labels = {
            MonitorState.STOPPED: "Synchronization stopped",
            MonitorState.STARTING: "Starting synchronization...",
            MonitorState.BACKEND_RUNNING: "Backend process running",
            MonitorState.MONITORING_INITIALIZED: "Monitoring initialized",
            MonitorState.INITIAL_RECONCILIATION: "Initial synchronization in progress...",
            MonitorState.SYNCED: "Synchronized (monitoring active)",
            MonitorState.DEGRADED: "Degraded or unknown synchronization status",
            MonitorState.STOPPING: "Stopping synchronization...",
            MonitorState.FAILED: "Synchronization failed",
        }
        return labels[self]


class ExitKind(Enum):
    """Classification of backend process termination."""

    NONE = "none"
    NORMAL = "normal"
    CRASH = "crash"
    UNEXPECTED = "unexpected"


@dataclass
class StateSnapshot:
    """Immutable view of the current monitor state."""

    state: MonitorState
    exit_kind: ExitKind
    last_exit_code: int | None
    last_successful_sync_at: datetime | None
    last_error: str
    shutdown_pending: bool


_ERROR_MARKERS = (
    "error:",
    "fatal",
    "exception",
    "authentication failed",
    "authorization failed",
    "http 401",
    "http 403",
    "giving up",
    "sync failed",
    "synchronization failed",
    "cannot connect",
)

_SYNCED_MARKERS = (
    "sync with onedrive is complete",
    "synchronization complete",
    "initial sync complete",
)

_RECONCILIATION_MARKERS = (
    "syncing changes from onedrive",
    "starting a sync with onedrive",
    "processing ",
    "downloading ",
    "uploading ",
    "applying changes",
)

_MONITOR_INIT_MARKERS = (
    "initializing the onedrive api",
    "initializing monitor",
    "monitor initialized",
    "starting onedrive monitor",
    "listening for changes",
)


class SyncStateMachine:
    """Tracks backend lifecycle and conservative output-driven sync states."""

    def __init__(self) -> None:
        self._state = MonitorState.STOPPED
        self._exit_kind = ExitKind.NONE
        self._last_exit_code: int | None = None
        self._last_successful_sync_at: datetime | None = None
        self._last_error = ""
        self._shutdown_pending = False

    def snapshot(self) -> StateSnapshot:
        """Return a snapshot of the current state."""
        return StateSnapshot(
            state=self._state,
            exit_kind=self._exit_kind,
            last_exit_code=self._last_exit_code,
            last_successful_sync_at=self._last_successful_sync_at,
            last_error=self._last_error,
            shutdown_pending=self._shutdown_pending,
        )

    def on_start_requested(self) -> None:
        """Transition to STARTING when preflight succeeds and launch begins."""
        self._state = MonitorState.STARTING
        self._exit_kind = ExitKind.NONE
        self._last_exit_code = None
        self._last_error = ""
        self._shutdown_pending = False

    def on_start_failed(self, reason: str) -> None:
        """Transition to FAILED when preflight or process launch fails."""
        self._state = MonitorState.FAILED
        self._exit_kind = ExitKind.UNEXPECTED
        self._last_error = reason
        self._shutdown_pending = False

    def on_process_started(self) -> None:
        """Transition to BACKEND_RUNNING unless shutdown is already pending."""
        if self._shutdown_pending:
            self._state = MonitorState.STOPPING
            return
        self._state = MonitorState.BACKEND_RUNNING

    def on_stop_requested(self) -> None:
        """Mark shutdown pending and transition to STOPPING."""
        if self._state in (MonitorState.STOPPED, MonitorState.FAILED):
            return
        self._shutdown_pending = True
        self._state = MonitorState.STOPPING

    def on_process_finished(self, exit_code: int, crashed: bool) -> None:
        """Classify exit as NORMAL, CRASH, or UNEXPECTED and update state."""
        self._last_exit_code = exit_code
        was_stopping = self._shutdown_pending
        self._shutdown_pending = False

        if crashed:
            self._exit_kind = ExitKind.CRASH
            self._state = MonitorState.FAILED
            self._last_error = f"Backend crashed (exit code {exit_code})."
            return

        if was_stopping and exit_code == 0:
            self._exit_kind = ExitKind.NORMAL
            self._state = MonitorState.STOPPED
            self._last_error = ""
            return

        if was_stopping:
            self._exit_kind = ExitKind.UNEXPECTED
            self._state = MonitorState.FAILED
            self._last_error = f"Backend exited during shutdown with code {exit_code}."
            return

        # Unexpected exit without user stop request (even if exit_code == 0).
        self._exit_kind = ExitKind.UNEXPECTED
        self._state = MonitorState.FAILED
        self._last_error = f"Backend exited unexpectedly with code {exit_code}."

    def interpret_output_line(
        self,
        line: str,
        now: datetime | None = None,
    ) -> MonitorState:
        """Update state conservatively from a single decoded output line.

        Unknown output never establishes SYNCED.
        """
        if self._state in (
            MonitorState.STOPPED,
            MonitorState.STOPPING,
            MonitorState.FAILED,
        ):
            return self._state

        lowered = line.strip().lower()
        if not lowered:
            return self._state

        # Check error markers before any success markers.
        if any(marker in lowered for marker in _ERROR_MARKERS):
            self._state = MonitorState.DEGRADED
            self._last_error = line.strip()
            return self._state

        if any(marker in lowered for marker in _SYNCED_MARKERS):
            timestamp = now if now is not None else datetime.now(timezone.utc)
            self._last_successful_sync_at = timestamp
            self._state = MonitorState.SYNCED
            return self._state

        if any(marker in lowered for marker in _RECONCILIATION_MARKERS):
            if self._state != MonitorState.SYNCED:
                self._state = MonitorState.INITIAL_RECONCILIATION
            return self._state

        if any(marker in lowered for marker in _MONITOR_INIT_MARKERS):
            if self._state in (
                MonitorState.STARTING,
                MonitorState.BACKEND_RUNNING,
            ):
                self._state = MonitorState.MONITORING_INITIALIZED
            return self._state

        return self._state
