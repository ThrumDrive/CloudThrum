"""Transactional synthetic-only configuration manager with persistent recovery."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cloudthrum.core._fs_safety import open_private_regular_file, validate_private_directory
from cloudthrum.core.locking import InstanceLock
from cloudthrum.core.process_check import ProcessInspector
from cloudthrum.core.rule_planner import RulePlanResult


class ConfigTransactionError(RuntimeError):
    """Raised when a configuration transaction is blocked, interrupted, or rolled back."""


@dataclass(frozen=True)
class ConfigSnapshot:
    """Identity snapshot of `config` and `sync_list` before transaction."""

    config_path: Path
    sync_list_path: Path
    config_sha256: str
    sync_list_sha256: str


@dataclass(frozen=True)
class RecoveryOutcome:
    """Outcome of recovering an interrupted configuration transaction."""

    recovered: bool
    config_restored: bool
    backend_db_note: str
    message: str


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


def _fsync_dir(directory: Path) -> None:
    try:
        dfd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def _write_exclusive_private_bytes(path: Path, data: bytes) -> None:
    if path.exists() or path.is_symlink():
        raise ConfigTransactionError(f"Refusing to overwrite existing path: {path}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        written = 0
        while written < len(data):
            written += os.write(fd, data[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


class TransactionalConfigManager:
    """Safely coordinates, backs up, dry-runs, and atomically replaces `sync_list`.

    `operational_mutations_enabled` defaults to False in M2 until backend
    discovery and `--resync` recovery semantics are independently approved.
    """

    def __init__(
        self,
        operational_mutations_enabled: bool = False,
        process_inspector: ProcessInspector | None = None,
    ) -> None:
        self.operational_mutations_enabled = operational_mutations_enabled
        self._inspector = process_inspector

    def recover_interrupted_transaction(
        self,
        config_dir: Path,
        state_dir: Path,
    ) -> RecoveryOutcome:
        """Detect leftover `tx-state.json` and restore `sync_list` bytes from backup.

        Note: Restoring `sync_list` bytes does NOT restore OneDrive's SQLite
        synchronization database (`items.sqlite3`) if a `--resync` already ran.
        """
        tx_file = state_dir / "tx-state.json"
        if not tx_file.exists() and not tx_file.is_symlink():
            return RecoveryOutcome(
                recovered=False,
                config_restored=False,
                backend_db_note="No interrupted transaction detected.",
                message="Clean state.",
            )
        if tx_file.is_symlink() or not tx_file.is_file():
            raise ConfigTransactionError(f"Unsafe transaction state file: {tx_file}")

        tx_data = json.loads(tx_file.read_text(encoding="utf-8"))
        backup_path = Path(tx_data["backup_path"])
        sync_list_path = config_dir / "sync_list"
        expected_bak_sha = tx_data["sync_list_sha256"]

        if backup_path.is_symlink() or not backup_path.is_file():
            raise ConfigTransactionError(f"Missing or unsafe backup file: {backup_path}")
        if hashlib.sha256(backup_path.read_bytes()).hexdigest() != expected_bak_sha:
            raise ConfigTransactionError(
                f"Backup hash mismatch during recovery: {backup_path}"
            )

        os.replace(backup_path, sync_list_path)
        _fsync_dir(config_dir)
        tx_file.unlink()
        return RecoveryOutcome(
            recovered=True,
            config_restored=True,
            backend_db_note=(
                "Configuration bytes were restored, but OneDrive's SQLite database "
                "state is not automatically rolled back by restoring sync_list."
            ),
            message="Interrupted configuration transaction recovered from backup.",
        )

    def apply_plan(
        self,
        snapshot: ConfigSnapshot,
        plan: RulePlanResult,
        state_dir: Path,
        monitor_running: bool = False,
        dry_run_runner: Callable[[Path], bool] | None = None,
    ) -> Path:
        """Apply `plan` transactionally with lock, process check, persistent state, and rollback."""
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
        if self._inspector is not None:
            check = self._inspector.check_competing()
            if not check.is_clear:
                raise ConfigTransactionError(
                    f"Transaction blocked by competing backend check: {check.message}"
                )
        if not plan.ok:
            raise ConfigTransactionError(
                "Cannot apply invalid rule plan: " + "; ".join(plan.errors)
            )

        validate_private_directory(state_dir)
        tx_lock = InstanceLock(state_dir / "cloudthrum-tx.lock")
        if not tx_lock.acquire():
            raise ConfigTransactionError(
                "Another configuration transaction is already in progress."
            )

        tx_state_path = state_dir / "tx-state.json"
        try:
            if tx_state_path.exists() or tx_state_path.is_symlink():
                raise ConfigTransactionError(
                    f"Unresolved previous transaction state exists at {tx_state_path}; "
                    "run recovery before starting a new transaction."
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
            _write_exclusive_private_bytes(backup_path, original_bytes)

            tx_payload = {
                "phase": "backup_created",
                "backup_path": str(backup_path),
                "config_sha256": snapshot.config_sha256,
                "sync_list_sha256": snapshot.sync_list_sha256,
                "created_at": ts,
            }
            _write_exclusive_private_bytes(
                tx_state_path,
                (json.dumps(tx_payload, indent=2) + "\n").encode("utf-8"),
            )

            proposed_bytes = ("\n".join(plan.proposed_rules) + "\n").encode("utf-8")
            tmp_path = sync_list_path.with_name(f".sync_list.tmp.{os.getpid()}")
            _write_exclusive_private_bytes(tmp_path, proposed_bytes)

            try:
                os.replace(tmp_path, sync_list_path)
                _fsync_dir(sync_list_path.parent)
                if dry_run_runner is not None and not dry_run_runner(sync_list_path):
                    raise ConfigTransactionError(
                        "Dry-run validation failed; restoring sync_list backup "
                        "(note: dry-run uses an isolated DB copy)."
                    )
                tx_state_path.unlink()
            except Exception as exc:
                try:
                    os.replace(backup_path, sync_list_path)
                    _fsync_dir(sync_list_path.parent)
                    if tx_state_path.exists():
                        tx_state_path.unlink()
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
        finally:
            tx_lock.release()
