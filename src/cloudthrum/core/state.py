"""Synchronization state machine with anchored OneDrive 2.5.12 output semantics."""

from __future__ import annotations

import re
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
    RECONCILING = "reconciling"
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
            MonitorState.RECONCILING: "Synchronizing changes...",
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


@dataclass(frozen=True)
class StateSnapshot:
    """Immutable view of the current monitor state."""

    state: MonitorState
    exit_kind: ExitKind
    last_exit_code: int | None
    last_successful_sync_at: datetime | None
    last_error: str
    shutdown_pending: bool


_MONITOR_INIT_RE = re.compile(
    r"^(?:Initializing the OneDrive API(?:\s*\.\.\.)?|"
    r"Initializing monitor(?:\s*\.\.\.)?|"
    r"Monitor initialized|"
    r"Starting onedrive monitor(?:\s*\.\.\.)?|"
    r"Listening for changes(?:\s*\.\.\.)?)$"
)

_RECONCILIATION_RE = re.compile(
    r"^(?:Syncing changes from OneDrive(?:\s*\.\.\.)?|"
    r"Starting a sync with OneDrive(?:\s*\.\.\.)?|"
    r"Processing \d+ .*|"
    r"Downloading (?:file|new file|modified file).*|"
    r"Uploading (?:file|new file|modified file).*|"
    r"Applying changes of .*)$"
)

_SYNCED_RE = re.compile(
    r"^(?:Sync with (?:Microsoft )?OneDrive is complete\.?|"
    r"Synchronization complete\.?|"
    r"Initial sync complete\.?)$"
)

_ERROR_RE = re.compile(
    r"^(?:ERROR:|FATAL:|Exception:|Authentication failed|Authorization failed|"
    r"HTTP 401|HTTP 403|Giving up|Sync failed|Synchronization failed|"
    r"Cannot connect|Failed to .*)"
)


class SyncStateMachine:
    """Tracks backend lifecycle and conservative anchored output-driven sync states."""

    def __init__(self) -> None:
        self._state = MonitorState.STOPPED
        self._exit_kind = ExitKind.NONE
        self._last_exit_code: int | None = None
        self._last_successful_sync_at: datetime | None = None
        self._last_error = ""
        self._shutdown_pending = False
        self._initial_sync_completed = False

    def snapshot(self) -> StateSnapshot:
        """Return an immutable snapshot of the current state."""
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
        self._initial_sync_completed = False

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

        self._exit_kind = ExitKind.UNEXPECTED
        self._state = MonitorState.FAILED
        self._last_error = f"Backend exited unexpectedly with code {exit_code}."

    def interpret_output_line(
        self,
        line: str,
        now: datetime | None = None,
        truncated: bool = False,
    ) -> MonitorState:
        """Update state conservatively from an anchored OneDrive 2.5.12 line.

        Truncated, unknown, or negative output never establishes SYNCED.
        """
        if truncated:
            return self._state

        if self._state in (
            MonitorState.STOPPED,
            MonitorState.STOPPING,
            MonitorState.FAILED,
        ):
            return self._state

        stripped = line.strip()
        if not stripped:
            return self._state

        if _ERROR_RE.match(stripped):
            self._state = MonitorState.DEGRADED
            self._last_error = stripped
            return self._state

        if _SYNCED_RE.match(stripped):
            timestamp = now if now is not None else datetime.now(timezone.utc)
            self._last_successful_sync_at = timestamp
            self._last_error = ""
            self._initial_sync_completed = True
            self._state = MonitorState.SYNCED
            return self._state

        if _RECONCILIATION_RE.match(stripped):
            self._state = (
                MonitorState.RECONCILING
                if self._initial_sync_completed
                else MonitorState.INITIAL_RECONCILIATION
            )
            return self._state

        if _MONITOR_INIT_RE.match(stripped):
            if self._state in (
                MonitorState.STARTING,
                MonitorState.BACKEND_RUNNING,
            ):
                self._state = MonitorState.MONITORING_INITIALIZED
            return self._state

        return self._state
