"""Read-only fail-closed selective-profile configuration and preflight validation."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cloudthrum.core.process_check import ProcessInspector

_MAX_CONFIG_BYTES = 256 * 1024

_UNSAFE_TRUE_KEYS = frozenset(
    {
        "resync",
        "upload_only",
        "download_only",
        "local_first",
        "force_sync",
    }
)

_ROOT_EXCLUSION_PATTERNS = frozenset({"!*", "!/*", "!/"})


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


def _read_regular_text_file(path: Path, label: str) -> tuple[str | None, str]:
    """Read a bounded regular non-symlink text file safely."""
    if path.is_symlink():
        return None, f"{label} must not be a symlink: {path}"
    if not path.exists():
        return None, f"Required {label} does not exist: {path}"

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return None, f"Unable to open {label} ({path}): {exc}"

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"{label} is not a regular file: {path}"
        if st.st_size > _MAX_CONFIG_BYTES:
            return None, f"{label} exceeds maximum safe size ({_MAX_CONFIG_BYTES} bytes)."
        raw = os.read(fd, _MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        return None, f"Unable to read {label} ({path}): {exc}"
    finally:
        os.close(fd)

    try:
        return raw.decode("utf-8"), ""
    except UnicodeDecodeError:
        return None, f"{label} is not valid UTF-8: {path}"


def _parse_onedrive_config(text: str) -> tuple[dict[str, str] | None, str]:
    """Parse OneDrive `key = value` config, rejecting duplicate or malformed lines."""
    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if "=" not in line:
            return None, f"Malformed OneDrive config line {lineno}: missing '='."
        key, val = line.split("=", 1)
        key = key.strip().lower()
        if not key:
            return None, f"Malformed OneDrive config line {lineno}: empty key."
        if key in parsed:
            return None, f"Ambiguous duplicate key '{key}' in OneDrive config."
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        parsed[key] = val
    return parsed, ""


def _validate_config_and_sync_list(profile: ProfileConfig) -> PreflightResult:
    """Fail-closed read-only validation of `config` and `sync_list`."""
    config_text, err = _read_regular_text_file(
        profile.config_dir / "config", "OneDrive config"
    )
    if config_text is None:
        return PreflightResult(ok=False, reason=err)

    config_map, parse_err = _parse_onedrive_config(config_text)
    if config_map is None:
        return PreflightResult(ok=False, reason=parse_err)

    for unsafe_key in sorted(_UNSAFE_TRUE_KEYS):
        if config_map.get(unsafe_key, "").strip().lower() == "true":
            return PreflightResult(
                ok=False,
                reason=f"Unsafe OneDrive option '{unsafe_key} = true' is blocked.",
            )

    raw_sync_dir = config_map.get("sync_dir", "").strip()
    if not raw_sync_dir:
        return PreflightResult(
            ok=False,
            reason="OneDrive config must explicitly declare 'sync_dir'.",
        )

    configured_sync_dir = Path(os.path.expanduser(raw_sync_dir)).resolve()
    expected_sync_dir = profile.sync_dir.resolve()
    if configured_sync_dir != expected_sync_dir:
        return PreflightResult(
            ok=False,
            reason=(
                f"Configured sync_dir ({configured_sync_dir}) does not match "
                f"expected profile sync root ({expected_sync_dir})."
            ),
        )

    sync_list_text, sl_err = _read_regular_text_file(
        profile.config_dir / "sync_list", "OneDrive sync_list"
    )
    if sync_list_text is None:
        return PreflightResult(ok=False, reason=sl_err)

    rules = [
        line.strip()
        for line in sync_list_text.splitlines()
        if line.strip() and not line.strip().startswith("#") and not line.strip().startswith(";")
    ]
    if not rules:
        return PreflightResult(
            ok=False,
            reason="OneDrive sync_list must contain at least one explicit selective rule.",
        )

    positive_rules = [r for r in rules if not r.startswith("!")]
    if not positive_rules:
        return PreflightResult(
            ok=False,
            reason="OneDrive sync_list must contain at least one positive inclusion rule.",
        )

    has_root_exclusion = (
        config_map.get("sync_root_files", "").strip().lower() == "false"
        or any(r in _ROOT_EXCLUSION_PATTERNS for r in rules)
    )
    if not has_root_exclusion:
        return PreflightResult(
            ok=False,
            reason=(
                "Selective profile must exclude sync root files "
                "(e.g. 'sync_root_files = \"false\"' in config or '!*' / '!/*' in sync_list)."
            ),
        )

    return PreflightResult(ok=True, reason="Selective profile configuration verified.")


def validate_profile_preflight(
    profile: ProfileConfig,
    process_inspector: ProcessInspector,
) -> PreflightResult:
    """Validate executable, selective config, and competing-process safety.

    Never reads token files or edits configuration inside `profile.config_dir`.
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

    if profile.config_dir.is_symlink() or not profile.config_dir.is_dir():
        return PreflightResult(
            ok=False,
            reason=(
                "Required OneDrive configuration directory is missing or invalid: "
                f"{profile.config_dir}"
            ),
        )

    if profile.sync_dir.is_symlink():
        return PreflightResult(
            ok=False,
            reason=f"Sync root must not be a symlink: {profile.sync_dir}",
        )

    config_check = _validate_config_and_sync_list(profile)
    if not config_check.ok:
        return config_check

    check = process_inspector.check_competing()
    if not check.is_clear:
        return PreflightResult(ok=False, reason=check.message)

    return PreflightResult(ok=True, reason="Preflight checks passed.")
