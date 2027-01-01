"""Hardened transactional configuration manager with shared monitor exclusion."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cloudthrum.core._fs_safety import validate_private_directory
from cloudthrum.core.locking import InstanceLock, LockAcquisitionError
from cloudthrum.core.process_check import ProcessInspector
from cloudthrum.core.rule_planner import RulePlanResult

_TX_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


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


def _validate_owned_regular(path: Path, label: str) -> bytes:
    try:
        lst = os.lstat(path)
    except FileNotFoundError as exc:
        raise ConfigTransactionError(f"Missing {label}: {path}") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise ConfigTransactionError(f"{label} must be a regular non-symlink file: {path}")
    if lst.st_nlink != 1:
        raise ConfigTransactionError(f"Refusing hardlinked {label}: {path}")
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is not None and lst.st_uid != uid:
        raise ConfigTransactionError(f"Unsafe UID on {label}: {path}")
    return path.read_bytes()


def capture_config_snapshot(config_dir: Path) -> ConfigSnapshot:
    """Read and hash regular non-symlink `config` and `sync_list` files."""
    if config_dir.is_symlink() or not config_dir.is_dir():
        raise ConfigTransactionError(f"Invalid config_dir: {config_dir}")
    config_path = config_dir / "config"
    sync_list_path = config_dir / "sync_list"
    cfg_bytes = _validate_owned_regular(config_path, "config")
    sl_bytes = _validate_owned_regular(sync_list_path, "sync_list")

    return ConfigSnapshot(
        config_path=config_path,
        sync_list_path=sync_list_path,
        config_sha256=hashlib.sha256(cfg_bytes).hexdigest(),
        sync_list_sha256=hashlib.sha256(sl_bytes).hexdigest(),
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
    """Safely coordinates, backs up, validates, and atomically replaces `sync_list`.

    Requires mandatory `ProcessInspector` and shares `cloudthrum-profile-op.lock`
    with `MonitorController`. `operational_mutations_enabled` defaults to False.
    """

    def __init__(
        self,
        process_inspector: ProcessInspector,
        operational_mutations_enabled: bool = False,
    ) -> None:
        if process_inspector is None:
            raise ValueError("ProcessInspector is mandatory for TransactionalConfigManager.")
        self._inspector = process_inspector
        self.operational_mutations_enabled = operational_mutations_enabled

    def _acquire_shared_lock_and_check_backend(self, state_dir: Path) -> InstanceLock:
        try:
            validate_private_directory(state_dir)
            op_lock = InstanceLock(state_dir / "cloudthrum-profile-op.lock")
            if not op_lock.acquire():
                raise ConfigTransactionError(
                    "Profile exclusion lock is held by an active monitor or transaction."
                )
        except LockAcquisitionError as exc:
            raise ConfigTransactionError(f"Unable to acquire exclusion lock: {exc}") from exc

        check = self._inspector.check_competing()
        if not check.is_clear:
            op_lock.release()
            raise ConfigTransactionError(
                f"Blocked by competing backend check: {check.message}"
            )
        return op_lock

    def recover_interrupted_transaction(
        self,
        config_dir: Path,
        state_dir: Path,
    ) -> RecoveryOutcome:
        """Recover an interrupted transaction with full lock, inspector, and hash checks."""
        op_lock = self._acquire_shared_lock_and_check_backend(state_dir)
        try:
            tx_file = state_dir / "tx-state.json"
            if not tx_file.exists() and not tx_file.is_symlink():
                return RecoveryOutcome(
                    recovered=False,
                    config_restored=False,
                    backend_db_note="No interrupted transaction detected.",
                    message="Clean state.",
                )

            tx_raw = _validate_owned_regular(tx_file, "transaction state")
            tx_data = json.loads(tx_raw.decode("utf-8"))
            if not isinstance(tx_data, dict):
                raise ConfigTransactionError("Malformed tx-state.json object.")

            tx_id = tx_data.get("tx_id", "")
            phase = tx_data.get("phase", "")
            orig_sl_sha = tx_data.get("original_sync_list_sha256", "")
            prop_sl_sha = tx_data.get("proposed_sync_list_sha256", "")
            if (
                not isinstance(tx_id, str)
                or not _TX_ID_RE.match(tx_id)
                or not isinstance(orig_sl_sha, str)
                or not _HEX64_RE.match(orig_sl_sha)
            ):
                raise ConfigTransactionError("Invalid tx_id or digest in tx-state.json.")

            # Independently derive backup path under state_dir (never trust arbitrary path).
            backup_path = state_dir / f"sync_list.bak.{tx_id}"
            bak_bytes = _validate_owned_regular(backup_path, "transaction backup")
            if hashlib.sha256(bak_bytes).hexdigest() != orig_sl_sha:
                raise ConfigTransactionError(
                    "Backup digest does not match original_sync_list_sha256."
                )

            sync_list_path = config_dir / "sync_list"
            curr_sl_bytes = _validate_owned_regular(sync_list_path, "sync_list")
            curr_sl_sha = hashlib.sha256(curr_sl_bytes).hexdigest()
            if curr_sl_sha not in (orig_sl_sha, prop_sl_sha):
                raise ConfigTransactionError(
                    "sync_list was externally modified; refusing automatic recovery overwrite."
                )

            if phase == "config_restored_verification_pending":
                return RecoveryOutcome(
                    recovered=False,
                    config_restored=False,
                    backend_db_note=(
                        "Configuration bytes were already restored, but backend "
                        "consistency verification is still pending."
                    ),
                    message=(
                        "Backend verification pending; monitoring remains blocked "
                        "until resolve_verified_recovery() confirms consistency."
                    ),
                )

            if phase in (
                "index_rebuild_in_progress",
                "backend_outcome_uncertain",
                "ambiguous_backend_effect",
                "rebuilding_index",
            ):
                # Restore sync_list bytes, but keep tx-state.json in
                # config_restored_verification_pending so monitoring stays blocked.
                tmp_restore = config_dir / f".sync_list.restore.{os.getpid()}"
                _write_exclusive_private_bytes(tmp_restore, bak_bytes)
                os.replace(tmp_restore, sync_list_path)
                _fsync_dir(config_dir)
                tx_data["phase"] = "config_restored_verification_pending"
                tmp_tx = state_dir / f".tx-state.tmp.{os.getpid()}"
                _write_exclusive_private_bytes(
                    tmp_tx, (json.dumps(tx_data, indent=2) + "\n").encode("utf-8")
                )
                os.replace(tmp_tx, tx_file)
                _fsync_dir(state_dir)
                return RecoveryOutcome(
                    recovered=True,
                    config_restored=True,
                    backend_db_note=(
                        "Interrupted/ambiguous backend resync occurred; sync_list bytes "
                        "were restored, but OneDrive's SQLite database and local files "
                        "require verification before monitoring can resume."
                    ),
                    message="Restored sync_list; backend verification still pending.",
                )

            if curr_sl_sha != orig_sl_sha:
                tmp_restore = config_dir / f".sync_list.restore.{os.getpid()}"
                _write_exclusive_private_bytes(tmp_restore, bak_bytes)
                os.replace(tmp_restore, sync_list_path)
                _fsync_dir(config_dir)
            tx_file.unlink()
            return RecoveryOutcome(
                recovered=True,
                config_restored=True,
                backend_db_note=(
                    "Configuration bytes were restored; backend synchronization database "
                    "and local files are not modified by restoring sync_list."
                ),
                message="Interrupted configuration transaction recovered from backup.",
            )
        finally:
            op_lock.release()

    def resolve_verified_recovery(
        self,
        config_dir: Path,
        state_dir: Path,
        verification_evidence: str,
    ) -> RecoveryOutcome:
        """Close a persistent recovery hold after explicit backend verification evidence."""
        evidence = verification_evidence.strip()
        if not evidence:
            raise ConfigTransactionError(
                "Explicit backend verification evidence is required to resolve recovery."
            )
        op_lock = self._acquire_shared_lock_and_check_backend(state_dir)
        try:
            tx_file = state_dir / "tx-state.json"
            if not tx_file.exists() and not tx_file.is_symlink():
                raise ConfigTransactionError("No pending recovery state found.")
            tx_raw = _validate_owned_regular(tx_file, "transaction state")
            tx_data = json.loads(tx_raw.decode("utf-8"))
            if not isinstance(tx_data, dict):
                raise ConfigTransactionError("Malformed tx-state.json object.")
            if tx_data.get("phase") != "config_restored_verification_pending":
                raise ConfigTransactionError(
                    f"Cannot mark recovery verified from phase {tx_data.get('phase')!r}; "
                    "run recover_interrupted_transaction() first."
                )
            orig_sl_sha = tx_data.get("original_sync_list_sha256", "")
            curr_sl_bytes = _validate_owned_regular(config_dir / "sync_list", "sync_list")
            if hashlib.sha256(curr_sl_bytes).hexdigest() != orig_sl_sha:
                raise ConfigTransactionError(
                    "sync_list does not match original digest during recovery verification."
                )
            tx_data["phase"] = "verified_complete"
            tx_data["verification_evidence"] = evidence[:256]
            tmp_tx = state_dir / f".tx-state.tmp.{os.getpid()}"
            _write_exclusive_private_bytes(
                tmp_tx, (json.dumps(tx_data, indent=2) + "\n").encode("utf-8")
            )
            os.replace(tmp_tx, tx_file)
            _fsync_dir(state_dir)
            tx_file.unlink()
            return RecoveryOutcome(
                recovered=True,
                config_restored=False,
                backend_db_note=f"Recovery verified ({evidence[:128]}).",
                message="Backend recovery verified; monitoring may now resume.",
            )
        finally:
            op_lock.release()

    def apply_plan(
        self,
        snapshot: ConfigSnapshot,
        plan: RulePlanResult,
        state_dir: Path,
        dry_run_runner: Callable[[Path], bool],
        resync_runner: Callable[[Path], bool] | None = None,
    ) -> Path:
        """Apply `plan` transactionally with shared lock, inspector, persistent state, and rollback."""
        if not self.operational_mutations_enabled:
            raise ConfigTransactionError(
                "Operational configuration changes are disabled in M2 until "
                "backend discovery and resync recovery are independently approved."
            )
        if not plan.ok:
            raise ConfigTransactionError(
                "Cannot apply invalid rule plan: " + "; ".join(plan.errors)
            )

        op_lock = self._acquire_shared_lock_and_check_backend(state_dir)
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

            tx_id = (
                datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                + "-"
                + secrets.token_hex(4)
            )
            backup_path = state_dir / f"sync_list.bak.{tx_id}"
            original_bytes = _validate_owned_regular(snapshot.sync_list_path, "sync_list")
            _write_exclusive_private_bytes(backup_path, original_bytes)

            proposed_bytes = ("\n".join(plan.proposed_rules) + "\n").encode("utf-8")
            proposed_sha = hashlib.sha256(proposed_bytes).hexdigest()

            def _write_tx_state(phase: str) -> None:
                payload = {
                    "tx_id": tx_id,
                    "phase": phase,
                    "original_config_sha256": snapshot.config_sha256,
                    "original_sync_list_sha256": snapshot.sync_list_sha256,
                    "proposed_sync_list_sha256": proposed_sha,
                }
                tmp_tx = state_dir / f".tx-state.tmp.{os.getpid()}"
                _write_exclusive_private_bytes(
                    tmp_tx, (json.dumps(payload, indent=2) + "\n").encode("utf-8")
                )
                os.replace(tmp_tx, tx_state_path)
                _fsync_dir(state_dir)

            _write_tx_state("backup_prepared")

            tmp_path = snapshot.sync_list_path.with_name(f".sync_list.tmp.{os.getpid()}")
            _write_exclusive_private_bytes(tmp_path, proposed_bytes)

            try:
                # Validate proposed rules in isolation BEFORE replacing operational sync_list.
                _write_tx_state("validation_pending")
                if not dry_run_runner(tmp_path):
                    tx_state_path.unlink()
                    raise ConfigTransactionError(
                        "Isolated dry-run validation failed before replacement; "
                        "operational sync_list was not modified."
                    )

                # Revalidate configuration identity and competing processes immediately before replacement.
                recheck_cfg = capture_config_snapshot(snapshot.config_path.parent)
                if (
                    recheck_cfg.config_sha256 != snapshot.config_sha256
                    or recheck_cfg.sync_list_sha256 != snapshot.sync_list_sha256
                ):
                    tx_state_path.unlink()
                    raise ConfigTransactionError(
                        "Configuration changed externally before replacement; aborting."
                    )
                recheck = self._inspector.check_competing()
                if not recheck.is_clear:
                    tx_state_path.unlink()
                    raise ConfigTransactionError(
                        f"Blocked by competing backend before replacement: {recheck.message}"
                    )

                _write_tx_state("replacement_pending")
                os.replace(tmp_path, snapshot.sync_list_path)
                _fsync_dir(snapshot.sync_list_path.parent)
                _write_tx_state("config_replaced")

                if resync_runner is not None:
                    _write_tx_state("index_rebuild_pending")
                    _write_tx_state("index_rebuild_in_progress")
                    try:
                        resync_ok = resync_runner(snapshot.sync_list_path)
                    except Exception as resync_exc:
                        _write_tx_state("backend_outcome_uncertain")
                        raise ConfigTransactionError(
                            f"Ambiguous backend resync interruption ({resync_exc}); "
                            "automatic retry disabled."
                        ) from resync_exc
                    if not resync_ok:
                        _write_tx_state("backend_outcome_uncertain")
                        raise ConfigTransactionError(
                            "Backend index rebuild failed; sync_list backup preserved and "
                            "automatic monitoring resume disabled."
                        )

                _write_tx_state("verified_complete")
                tx_state_path.unlink()
            except Exception as exc:
                # If backend resync started or outcome is uncertain, keep tx-state.json.
                if tx_state_path.exists():
                    try:
                        st_obj = json.loads(tx_state_path.read_text(encoding="utf-8"))
                        if st_obj.get("phase") in (
                            "index_rebuild_in_progress",
                            "backend_outcome_uncertain",
                            "config_restored_verification_pending",
                        ):
                            raise
                    except ConfigTransactionError:
                        raise
                    except Exception:
                        pass

                try:
                    curr_sl_bytes = _validate_owned_regular(snapshot.sync_list_path, "sync_list")
                    curr_sl_sha = hashlib.sha256(curr_sl_bytes).hexdigest()
                    if curr_sl_sha not in (snapshot.sync_list_sha256, proposed_sha):
                        raise ConfigTransactionError(
                            "sync_list was externally modified during transaction; "
                            "refusing automatic restoration."
                        )
                    if curr_sl_sha != snapshot.sync_list_sha256:
                        tmp_restore = snapshot.sync_list_path.with_name(
                            f".sync_list.restore.{os.getpid()}"
                        )
                        _write_exclusive_private_bytes(tmp_restore, original_bytes)
                        os.replace(tmp_restore, snapshot.sync_list_path)
                        _fsync_dir(snapshot.sync_list_path.parent)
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
            op_lock.release()
