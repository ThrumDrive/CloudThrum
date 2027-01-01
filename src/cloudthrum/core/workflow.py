"""Synthetic end-to-end selective-synchronization workflow coordinator."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cloudthrum.core.config_tx import (
    ConfigTransactionError,
    TransactionalConfigManager,
    capture_config_snapshot,
)
from cloudthrum.core.controller import MonitorController
from cloudthrum.core.discovery import RemoteFolderDiscoveryProvider
from cloudthrum.core.process_check import ProcessInspector
from cloudthrum.core.rule_planner import RulePlanResult, plan_sync_rules
from cloudthrum.core.selection import FolderSelectionModel


@dataclass(frozen=True)
class WorkflowExecutionResult:
    """Result of executing the end-to-end selective-synchronization workflow."""

    ok: bool
    backup_path: Path | None
    resumed_monitoring: bool
    plan: RulePlanResult
    message: str


def compute_plan_digest(
    plan: RulePlanResult,
    cfg_snap: ConfigSnapshot,
    account_id: str,
    drive_id: str,
) -> str:
    """Compute a canonical digest binding confirmation to exact plan, profile, and config."""
    payload = {
        "proposed_rules": list(plan.proposed_rules),
        "additions": list(plan.additions),
        "removals": list(plan.removals),
        "config_sha256": cfg_snap.config_sha256,
        "sync_list_sha256": cfg_snap.sync_list_sha256,
        "account_id": account_id,
        "drive_id": drive_id,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class SelectiveSyncWorkflowCoordinator:
    """Orchestrates the full M2 workflow with strict safety gates.

    Sequence: Discover -> Select -> Review -> Confirm -> Stop monitor ->
    Acquire exclusion -> Validate -> Back up -> Apply rules -> Rebuild index ->
    Verify -> Resume monitoring.

    Operational execution remains disabled unless `operational_mutations_enabled=True`
    is explicitly constructed for synthetic testing.
    """

    def __init__(
        self,
        controller: MonitorController,
        discovery_provider: RemoteFolderDiscoveryProvider,
        process_inspector: ProcessInspector,
        operational_mutations_enabled: bool = False,
    ) -> None:
        self._controller = controller
        self._discovery = discovery_provider
        self._inspector = process_inspector
        self._tx_manager = TransactionalConfigManager(
            process_inspector=process_inspector,
            operational_mutations_enabled=operational_mutations_enabled,
        )

    def execute_synthetic_workflow(
        self,
        selected_paths: set[str] | frozenset[str],
        confirmed: bool,
        expected_account_id: str,
        expected_drive_id: str,
        isolated_dry_run: Callable[[Path], bool],
        resync_runner: Callable[[Path], bool],
        stop_waiter: Callable[[], bool] | None = None,
        confirmed_plan_digest: str | None = None,
    ) -> WorkflowExecutionResult:
        """Run the full end-to-end workflow against synthetic profiles/backends."""
        snapshot = self._discovery.discover_folders()
        cfg_snap = capture_config_snapshot(self._controller.profile.config_dir)
        current_rules = tuple(
            line.strip()
            for line in cfg_snap.sync_list_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )

        model = FolderSelectionModel(
            snapshot=snapshot,
            current_sync_paths=set(current_rules),
        )
        for p in list(model.pending_selected_paths):
            if p not in selected_paths:
                model.set_selected(p, False)
        for p in selected_paths:
            model.set_selected(p, True)

        plan = plan_sync_rules(
            snapshot=snapshot,
            current_rules=current_rules,
            selected_paths=model.pending_selected_paths,
            blocked_exclusions=model.blocked_exclusions,
            expected_config_sha256=cfg_snap.config_sha256,
            actual_config_sha256=cfg_snap.config_sha256,
            expected_sync_list_sha256=cfg_snap.sync_list_sha256,
            actual_sync_list_sha256=cfg_snap.sync_list_sha256,
            expected_account_id=expected_account_id,
            expected_drive_id=expected_drive_id,
            require_authoritative_inventory=True,
        )
        if not plan.ok:
            return WorkflowExecutionResult(
                ok=False,
                backup_path=None,
                resumed_monitoring=False,
                plan=plan,
                message="Plan validation failed: " + "; ".join(plan.errors),
            )
        if not confirmed:
            return WorkflowExecutionResult(
                ok=False,
                backup_path=None,
                resumed_monitoring=False,
                plan=plan,
                message="User confirmation required before applying changes.",
            )
        if confirmed_plan_digest is not None:
            actual_digest = compute_plan_digest(
                plan, cfg_snap, expected_account_id, expected_drive_id
            )
            if confirmed_plan_digest != actual_digest:
                return WorkflowExecutionResult(
                    ok=False,
                    backup_path=None,
                    resumed_monitoring=False,
                    plan=plan,
                    message="Confirmation digest mismatch; review the updated plan before applying.",
                )

        # Stop monitor before acquiring exclusive transaction lock.
        if self._controller.is_running():
            self._controller.request_stop()
            if stop_waiter is not None and not stop_waiter():
                return WorkflowExecutionResult(
                    ok=False,
                    backup_path=None,
                    resumed_monitoring=False,
                    plan=plan,
                    message="Timed out waiting for monitor shutdown before transaction.",
                )

        def _isolated_temp_dry_run(proposed_sync_list: Path) -> bool:
            # Validate inside an isolated temporary config directory (no live DB/token touch).
            with tempfile.TemporaryDirectory() as tmp_conf:
                tmp_dir = Path(tmp_conf)
                shutil.copy2(cfg_snap.config_path, tmp_dir / "config")
                shutil.copy2(proposed_sync_list, tmp_dir / "sync_list")
                return isolated_dry_run(tmp_dir)

        try:
            backup = self._tx_manager.apply_plan(
                snapshot=cfg_snap,
                plan=plan,
                state_dir=self._controller.profile.state_dir,
                dry_run_runner=_isolated_temp_dry_run,
                resync_runner=resync_runner,
            )
        except ConfigTransactionError as exc:
            # Do NOT automatically resume monitoring after an unresolved/failed transaction.
            return WorkflowExecutionResult(
                ok=False,
                backup_path=None,
                resumed_monitoring=False,
                plan=plan,
                message=str(exc),
            )

        resumed = self._controller.preflight_and_start()
        return WorkflowExecutionResult(
            ok=True,
            backup_path=backup,
            resumed_monitoring=resumed,
            plan=plan,
            message="Selective synchronization rules updated and monitoring resumed.",
        )
