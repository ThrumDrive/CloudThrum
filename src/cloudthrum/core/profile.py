"""Read-only fail-closed narrow selective-profile configuration and preflight."""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cloudthrum.core.process_check import ProcessInspector

_MAX_CONFIG_BYTES = 64 * 1024

# Explicit allowlist of safe OneDrive 2.5.12 config keys for G3-A.
_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "sync_dir",
        "sync_root_files",
        "skip_dotfiles",
        "skip_symlinks",
        "monitor_interval",
        "rate_limit",
        "threads",
        "no_remote_delete",
        "use_recycle_bin",
    }
)

_BOOL_KEYS = frozenset({"skip_dotfiles", "skip_symlinks", "use_recycle_bin"})
_INT_KEYS = frozenset({"monitor_interval", "rate_limit", "threads"})

# Narrow literal-folder rule: leading '/', safe path chars, no wildcards or '..'.
_LITERAL_FOLDER_RULE_RE = re.compile(
    r"^/[A-Za-z0-9._ -]+(?:/[A-Za-z0-9._ -]+)*/?$"
)

# Explicit OneDrive 2.5.12 root-file exclusion tokens permitted in sync_list.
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
    """Non-blocking, bounded read of a regular non-symlink text file."""
    try:
        lstat_res = os.lstat(path)
    except FileNotFoundError:
        return None, f"Required {label} does not exist: {path}"
    except OSError as exc:
        return None, f"Unable to stat {label} ({path}): {exc}"

    if stat.S_ISLNK(lstat_res.st_mode):
        return None, f"{label} must not be a symlink: {path}"
    if not stat.S_ISREG(lstat_res.st_mode):
        return None, f"{label} is not a regular file: {path}"
    if lstat_res.st_size > _MAX_CONFIG_BYTES:
        return None, f"{label} exceeds maximum safe size ({_MAX_CONFIG_BYTES} bytes)."

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return None, f"Unable to open {label} ({path}): {exc}"

    try:
        fstat_res = os.fstat(fd)
        if not stat.S_ISREG(fstat_res.st_mode):
            return None, f"{label} is not a regular file: {path}"
        if fstat_res.st_size > _MAX_CONFIG_BYTES:
            return None, f"{label} exceeds maximum safe size ({_MAX_CONFIG_BYTES} bytes)."

        chunks: list[bytes] = []
        total = 0
        while total <= _MAX_CONFIG_BYTES:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _MAX_CONFIG_BYTES:
            return None, f"{label} exceeds maximum safe size ({_MAX_CONFIG_BYTES} bytes)."
        raw = b"".join(chunks)
    except OSError as exc:
        return None, f"Unable to read {label} ({path}): {exc}"
    finally:
        os.close(fd)

    try:
        return raw.decode("utf-8"), ""
    except UnicodeDecodeError:
        return None, f"{label} is not valid UTF-8: {path}"


def _parse_onedrive_config(text: str) -> tuple[dict[str, str] | None, str]:
    """Parse OneDrive `key = value` config, rejecting unknown, duplicate, or bad values."""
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
        if key not in _ALLOWED_CONFIG_KEYS:
            return None, f"Unsupported or unsafe OneDrive config key '{key}' is blocked."

        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]

        if key == "sync_root_files" and val.lower() != "false":
            return None, "OneDrive config 'sync_root_files' must be 'false' when specified."
        if key == "no_remote_delete" and val.lower() != "false":
            return None, "OneDrive config 'no_remote_delete' must be 'false' when specified."
        if key in _BOOL_KEYS and val.lower() not in ("true", "false"):
            return None, f"Invalid boolean value for '{key}' in OneDrive config."
        if key in _INT_KEYS and (not val.isdigit() or int(val) <= 0):
            return None, f"Invalid positive integer for '{key}' in OneDrive config."

        parsed[key] = val
    return parsed, ""


def _validate_literal_sync_list(
    rules: list[str],
    config_map: dict[str, str],
) -> PreflightResult:
    """Enforce narrow literal-folder selection under OneDrive 2.5.12 semantics.

    In abraunegg/onedrive 2.5.12, `sync_list` is an allow-list and
    `sync_root_files` defaults to "false" (excluding loose root files unless
    `sync_root_files = "true"` is explicitly configured).
    """
    if not rules:
        return PreflightResult(
            ok=False,
            reason="OneDrive sync_list must contain at least one explicit selective rule.",
        )

    if config_map.get("sync_root_files", "false").lower() != "false":
        return PreflightResult(
            ok=False,
            reason="Selective profile must keep 'sync_root_files' false/default.",
        )

    positive_rules: list[str] = []

    for rule in rules:
        if rule in _ROOT_EXCLUSION_PATTERNS:
            continue
        if rule.startswith("!"):
            return PreflightResult(
                ok=False,
                reason=f"Unsupported negative sync_list rule '{rule}' for G3-A.",
            )
        if ".." in rule.split("/"):
            return PreflightResult(
                ok=False,
                reason=f"Path traversal ('..') is forbidden in sync_list rule '{rule}'.",
            )
        if not _LITERAL_FOLDER_RULE_RE.match(rule):
            return PreflightResult(
                ok=False,
                reason=(
                    f"Broad, wildcard, or unsupported sync_list rule '{rule}' is blocked; "
                    "G3-A requires narrow literal folder rules (e.g. '/Googlebook-Sync-Test/')."
                ),
            )
        positive_rules.append(rule)

    if not positive_rules:
        return PreflightResult(
            ok=False,
            reason="OneDrive sync_list must contain at least one literal folder inclusion rule.",
        )

    return PreflightResult(ok=True, reason="Selective profile configuration verified.")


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

    raw_sync_dir = config_map.get("sync_dir", "").strip()
    if not raw_sync_dir:
        return PreflightResult(
            ok=False,
            reason="OneDrive config must explicitly declare 'sync_dir'.",
        )

    try:
        configured_sync_dir = Path(os.path.expanduser(raw_sync_dir)).resolve()
        expected_sync_dir = profile.sync_dir.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return PreflightResult(
            ok=False,
            reason=f"Unable to resolve sync_dir path: {exc}",
        )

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
    return _validate_literal_sync_list(rules, config_map)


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
