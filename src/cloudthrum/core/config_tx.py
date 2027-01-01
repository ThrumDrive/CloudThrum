"""Transactional synthetic-only configuration manager for M2."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cloudthrum.core.rule_planner import RulePlanResult


class ConfigTransactionError(RuntimeError):
    """Raised when a configuration transaction is blocked, modified, or rolled back."""


@dataclass(frozen=True)
class ConfigSnapshot:
    """Identity snapshot of `config` and `sync_list` before transaction."""

    config_path: Path
    sync_list_path: Path
    config_sha256: str
    sync_list_sha256: str


def capture_config_snapshot(config_dir: Path) -> ConfigSnapshot:
    """Read and hash regular non-symlink `config` and `sync_list` files."""
    config_path = config_dir / "config"
    sync_list_path = config_dir / "sync_list"
    for p, label in ((config_path, "config"), (sync_list_path, "sync_list")):
        if p.is_symlink() or not p.is_file():
            raise ConfigTransactionError(f"Invalid or missing {label}: {p}")

    return ConfigSnapshot(
        config_path=config_path,
        sync_list_path=sync_list_path,
        config_sha256=hashlib.sha256(config_path.read_bytes()).hexdigest(),
        sync_list_sha256=hashlib.sha256(sync_list_path.read_bytes()).hexdigest(),
    )


class TransactionalConfigManager:
    """Safely plans, backs up, dry-runs, and atomically replaces `sync_list`.

    `operational_mutations_enabled` defaults to False for M2 until backend
    discovery and `--resync` recovery semantics are independently approved.
    """

    def __init__(self, operational_mutations_enabled: bool = False) -> None:
        self.operational_mutations_enabled = operational_mutations_enabled

    def apply_plan(
        self,
        snapshot: ConfigSnapshot,
        plan: RulePlanResult,
        monitor_running: bool,
        dry_run_runner: Callable[[Path], bool] | None = None,
    ) -> Path:
        """Apply `plan` transactionally with backup, external-edit check, and rollback."""
        if not self.operational_mutations_enabled:
            raise ConfigTransactionError(
                "Operational configuration changes are disabled in M2 until "
                "backend discovery and resync recovery are independently approved."
            )
        if monitor_running:
            raise ConfigTransactionError(
                "Cannot modify synchronization rules while monitor is running. "
                "Stop monitoring first."
            )
        if not plan.ok:
            raise ConfigTransactionError(
                "Cannot apply invalid rule plan: " + "; ".join(plan.errors)
            )

        current = capture_config_snapshot(snapshot.config_path.parent)
        if (
            current.config_sha256 != snapshot.config_sha256
            or current.sync_list_sha256 != snapshot.sync_list_sha256
        ):
            raise ConfigTransactionError(
                "Configuration changed externally after plan creation; aborting."
            )

        sync_list_path = snapshot.sync_list_path
        if sync_list_path.is_symlink():
            raise ConfigTransactionError(f"Refusing symlink sync_list: {sync_list_path}")

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = sync_list_path.with_name(f"sync_list.bak.{ts}")
        original_bytes = sync_list_path.read_bytes()

        fd_bak = os.open(
            backup_path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | (os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else 0),
            0o600,
        )
        try:
            os.fchmod(fd_bak, 0o600)
            os.write(fd_bak, original_bytes)
            os.fsync(fd_bak)
        finally:
            os.close(fd_bak)

        proposed_bytes = ("\n".join(plan.proposed_rules) + "\n").encode("utf-8")
        tmp_path = sync_list_path.with_name(f".sync_list.tmp.{os.getpid()}")
        fd_tmp = os.open(
            tmp_path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | (os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else 0),
            0o600,
        )
        try:
            os.fchmod(fd_tmp, 0o600)
            os.write(fd_tmp, proposed_bytes)
            os.fsync(fd_tmp)
        finally:
            os.close(fd_tmp)

        try:
            os.replace(tmp_path, sync_list_path)
            if dry_run_runner is not None and not dry_run_runner(sync_list_path):
                raise ConfigTransactionError("Dry-run validation failed; restoring backup.")
        except Exception as exc:
            # Restore prior configuration from backup on any failure.
            try:
                os.replace(backup_path, sync_list_path)
            except OSError as restore_exc:
                raise ConfigTransactionError(
                    f"Transaction failed ({exc}) and backup restore failed ({restore_exc})."
                ) from restore_exc
            if isinstance(exc, ConfigTransactionError):
                raise
            raise ConfigTransactionError(f"Configuration transaction failed: {exc}") from exc
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        return backup_path
