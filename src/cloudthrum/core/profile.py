"""Profile configuration model and preflight validation."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cloudthrum.core.process_check import ProcessInspector


@dataclass(frozen=True)
class ProfileConfig:
    """Explicit configuration for a single CloudThrum synchronization profile."""

    name: str
    display_name: str
    config_dir: Path
    sync_dir: Path
    state_dir: Path
    lock_file: Path
    log_file: Path
    backend_executable: str | None


@dataclass(frozen=True)
class PreflightResult:
    """Outcome of validating profile prerequisites before backend launch."""

    ok: bool
    reason: str = ""


def default_personal_profile(
    home: Path | None = None,
    executable_resolver: Callable[[str], str | None] = shutil.which,
) -> ProfileConfig:
    """Build the default personal profile without reading any token files."""
    base_home = home if home is not None else Path.home()
    state_dir = base_home / ".local" / "state" / "onedrive-personal"
    return ProfileConfig(
        name="personal",
        display_name="Personal account | Selective synchronization",
        config_dir=base_home / ".config" / "onedrive-personal",
        sync_dir=base_home / "OneDrive-Personal",
        state_dir=state_dir,
        lock_file=state_dir / "cloudthrum.lock",
        log_file=state_dir / "cloudthrum.log",
        backend_executable=executable_resolver("onedrive"),
    )


def validate_profile_preflight(
    profile: ProfileConfig,
    process_inspector: ProcessInspector,
) -> PreflightResult:
    """Validate executable, config directory, and competing-process safety.

    Never reads token files or configuration secrets inside `profile.config_dir`.
    """
    if not profile.name.strip():
        return PreflightResult(ok=False, reason="Profile name must not be empty.")

    if not profile.backend_executable:
        return PreflightResult(
            ok=False,
            reason="OneDrive backend executable ('onedrive') was not found on PATH.",
        )

    exe_path = Path(profile.backend_executable)
    if not exe_path.is_file() or not os.access(exe_path, os.X_OK):
        return PreflightResult(
            ok=False,
            reason=(
                f"OneDrive backend executable is unavailable or not executable: "
                f"{profile.backend_executable}"
            ),
        )

    if not profile.config_dir.is_dir():
        return PreflightResult(
            ok=False,
            reason=(
                "Required OneDrive configuration directory does not exist: "
                f"{profile.config_dir}"
            ),
        )

    check = process_inspector.check_competing()
    if not check.is_clear:
        return PreflightResult(ok=False, reason=check.message)

    return PreflightResult(ok=True, reason="Preflight checks passed.")
