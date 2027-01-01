"""Conservative competing backend process inspection."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from enum import Enum
from typing import Protocol


class ProcessCheckStatus(Enum):
    """Outcome of checking for competing OneDrive backend processes."""

    CLEAR = "clear"
    COMPETING_FOUND = "competing_found"
    INSPECTION_FAILED = "inspection_failed"


@dataclass(frozen=True)
class ProcessCheckResult:
    """Result of a conservative competing-process inspection."""

    status: ProcessCheckStatus
    message: str
    pids: tuple[int, ...] = ()

    @property
    def is_clear(self) -> bool:
        """Return True only when inspection definitively found no competing process."""
        return self.status == ProcessCheckStatus.CLEAR


class ProcessInspector(Protocol):
    """Interface for inspecting whether a competing backend process is running."""

    def check_competing(self) -> ProcessCheckResult:
        """Return ProcessCheckResult without ever killing processes."""


class PgrepProcessInspector:
    """Inspects running processes using `pgrep -x onedrive` without a shell."""

    def __init__(self, process_name: str = "onedrive", timeout_seconds: float = 5.0) -> None:
        self._process_name = process_name
        self._timeout_seconds = timeout_seconds

    def check_competing(self) -> ProcessCheckResult:
        """Check for existing `onedrive` processes; never kills any process."""
        try:
            completed = subprocess.run(
                ["pgrep", "-x", self._process_name],
                capture_output=True,
                text=True,
                timeout=self._timeout_seconds,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return ProcessCheckResult(
                status=ProcessCheckStatus.INSPECTION_FAILED,
                message=(
                    "Cannot verify whether another OneDrive process is running "
                    f"({exc}). Start blocked."
                ),
            )

        if completed.returncode == 1:
            return ProcessCheckResult(
                status=ProcessCheckStatus.CLEAR,
                message="No competing OneDrive process detected.",
            )

        if completed.returncode == 0:
            pids = tuple(
                int(tok)
                for tok in completed.stdout.split()
                if tok.isdigit()
            )
            return ProcessCheckResult(
                status=ProcessCheckStatus.COMPETING_FOUND,
                message=(
                    "Another OneDrive process is already running "
                    f"(PIDs: {', '.join(map(str, pids)) or 'unknown'}). "
                    "Stop the external process before starting CloudThrum."
                ),
                pids=pids,
            )

        return ProcessCheckResult(
            status=ProcessCheckStatus.INSPECTION_FAILED,
            message=(
                f"Process inspection returned unexpected exit code "
                f"{completed.returncode}. Start blocked."
            ),
        )
