"""Portable unit tests for M2 remote discovery, selection, rule planning, and config tx."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cloudthrum.core.config_tx import (
    ConfigTransactionError,
    TransactionalConfigManager,
    capture_config_snapshot,
)
from cloudthrum.core.discovery import (
    DiscoveryCancelledError,
    DiscoveryFailedError,
    DiscoverySnapshot,
    PaginatedGraphDiscoveryAdapter,
    RemoteFolderNode,
)
from cloudthrum.core.process_check import ProcessCheckResult, ProcessCheckStatus
from cloudthrum.core.rule_planner import plan_sync_rules
from cloudthrum.core.selection import (
    FolderSelectionModel,
    LocalAvailability,
    SelectionState,
)


class _ClearInspector:
    def check_competing(self) -> ProcessCheckResult:
        return ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")


def _sample_snapshot(source_kind: str = "remote_live", age_minutes: int = 0) -> DiscoverySnapshot:
    now = datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
    nodes = (
        RemoteFolderNode("id-1", "Googlebook-Sync-Test", "/Googlebook-Sync-Test", "/", 0, 1024),
        RemoteFolderNode("id-2", "Projects 2027", "/Projects 2027", "/", 2, 4096),
        RemoteFolderNode("id-3", "Café ☕", "/Projects 2027/Café ☕", "/Projects 2027", 0, 512),
        RemoteFolderNode("id-4", "Archive", "/Projects 2027/Archive", "/Projects 2027", 0, 2048),
    )
    return DiscoverySnapshot(
        nodes=nodes,
        fetched_at=now,
        source_kind=source_kind,
        is_complete=True,
    )


class M2SelectiveSyncTests(unittest.TestCase):
    def test_paginated_graph_discovery_unicode_nested_and_cancellation(self) -> None:
        pages = {
            "/v1.0/me/drive/root/children?$select=id,name,folder,parentReference,size": {
                "value": [
                    {"id": "f1", "name": "Projects 2027", "folder": {"childCount": 1}, "size": 100},
                    {"id": "file1", "name": "ignored.txt", "size": 50},
                ],
                "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/drive/root/children?$skiptoken=page2",
            },
            "https://graph.microsoft.com/v1.0/me/drive/root/children?$skiptoken=page2": {
                "value": [
                    {"id": "f2", "name": "日本語", "folder": {"childCount": 0}, "size": 200},
                ]
            },
            "/v1.0/me/drive/items/f1/children?$select=id,name,folder,parentReference,size": {
                "value": [
                    {"id": "f3", "name": "Café ☕", "folder": {"childCount": 0}, "size": 300},
                ]
            },
        }
        adapter = PaginatedGraphDiscoveryAdapter(lambda url: pages[url])
        progress: list[int] = []
        snap = adapter.discover_folders(on_progress=progress.append)
        self.assertTrue(snap.is_complete)
        self.assertEqual([n.path for n in snap.nodes], ["/Projects 2027", "/日本語", "/Projects 2027/Café ☕"])
        self.assertTrue(progress)

        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(DiscoveryCancelledError):
            adapter.discover_folders(cancel_event=cancel)

        bad_adapter = PaginatedGraphDiscoveryAdapter(lambda _u: (_ for _ in ()).throw(OSError("net")))
        with self.assertRaises(DiscoveryFailedError):
            bad_adapter.discover_folders()

    def test_selection_parent_child_consistency_filter_discard_and_refresh(self) -> None:
        snap = _sample_snapshot()
        model = FolderSelectionModel(
            snapshot=snap,
            current_sync_paths={"/Googlebook-Sync-Test"},
            local_available_paths={"/Googlebook-Sync-Test"},
        )
        self.assertTrue(model.is_currently_synchronized("/Googlebook-Sync-Test"))
        self.assertTrue(model.is_locally_available("/Googlebook-Sync-Test"))
        self.assertFalse(model.is_locally_available("/Projects 2027"))

        # Select parent -> selects/covers descendants implicitly.
        model.set_selected("/Projects 2027", True)
        self.assertEqual(model.selection_state("/Projects 2027/Café ☕"), SelectionState.SELECTED)
        self.assertTrue(model.is_implicitly_included("/Projects 2027/Café ☕"))

        # Deselecting a child of a selected parent is blocked safely (no silent parent omission).
        model.set_selected("/Projects 2027/Archive", False)
        self.assertIn("/Projects 2027/Archive", model.blocked_exclusions)
        self.assertEqual(model.selection_state("/Projects 2027"), SelectionState.SELECTED)

        # Deselecting parent then selecting one child yields PARTIAL parent.
        model.set_selected("/Projects 2027", False)
        model.set_selected("/Projects 2027/Café ☕", True)
        self.assertEqual(model.selection_state("/Projects 2027"), SelectionState.PARTIAL)
        self.assertEqual(model.selection_state("/Projects 2027/Café ☕"), SelectionState.SELECTED)
        self.assertEqual(model.selection_state("/Projects 2027/Archive"), SelectionState.UNSELECTED)

        visible = model.filter_visible_paths("Café")
        self.assertEqual(visible, {"/Projects 2027", "/Projects 2027/Café ☕"})

        # Refresh preserves valid pending selection.
        model.refresh_inventory(_sample_snapshot())
        self.assertEqual(model.selection_state("/Projects 2027/Café ☕"), SelectionState.SELECTED)

        model.discard_changes()
        self.assertEqual(model.pending_selected_paths, frozenset({"/Googlebook-Sync-Test"}))

    def test_empty_and_incomplete_inventory_never_authorizes_removal(self) -> None:
        empty_snap = DiscoverySnapshot(
            nodes=(),
            fetched_at=datetime.now(timezone.utc),
            source_kind="remote_live",
            is_complete=False,
        )
        model = FolderSelectionModel(
            snapshot=_sample_snapshot(),
            current_sync_paths={"/Googlebook-Sync-Test"},
        )
        model.refresh_inventory(empty_snap)
        self.assertEqual(model.pending_selected_paths, frozenset({"/Googlebook-Sync-Test"}))

        plan = plan_sync_rules(
            snapshot=empty_snap,
            current_rules=("/Googlebook-Sync-Test/",),
            selected_paths={"/Projects 2027"},
        )
        self.assertFalse(plan.ok)
        self.assertTrue(any("empty or unavailable" in e.lower() for e in plan.errors))

    def test_rule_planner_normalization_unsafe_chars_stale_and_external_change(self) -> None:
        stale_snap = _sample_snapshot(source_kind="cached", age_minutes=120)
        plan = plan_sync_rules(
            snapshot=stale_snap,
            current_rules=("/Googlebook-Sync-Test/",),
            selected_paths={
                "/Googlebook-Sync-Test",
                "/Projects 2027",
                "/Projects 2027/Café ☕",  # redundant under /Projects 2027/
            },
            expected_config_sha256="aaa",
            actual_config_sha256="bbb",
        )
        self.assertFalse(plan.ok)
        self.assertTrue(any("externally" in e.lower() for e in plan.errors))
        self.assertGreaterEqual(len(plan.warnings), 2)
        self.assertEqual(plan.proposed_rules, ("/Googlebook-Sync-Test/", "/Projects 2027/"))
        self.assertTrue(plan.requires_resync)

        bad_plan = plan_sync_rules(
            snapshot=_sample_snapshot(),
            current_rules=("/Googlebook-Sync-Test/",),
            selected_paths={"/bad*wildcard"},
        )
        self.assertFalse(bad_plan.ok)
        self.assertTrue(any("wildcard" in e.lower() for e in bad_plan.errors))

    def test_transactional_config_backup_dry_run_restore_and_monitor_coordination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf_dir = Path(tmp) / "conf"
            state_dir = Path(tmp) / "state"
            conf_dir.mkdir(mode=0o700)
            (conf_dir / "config").write_text('sync_dir = "~/OneDrive-Personal"\n', encoding="utf-8")
            (conf_dir / "sync_list").write_text("/Googlebook-Sync-Test/\n", encoding="utf-8")
            snap = capture_config_snapshot(conf_dir)

            plan = plan_sync_rules(
                snapshot=_sample_snapshot(),
                current_rules=("/Googlebook-Sync-Test/",),
                selected_paths={"/Googlebook-Sync-Test", "/Projects 2027"},
            )
            self.assertTrue(plan.ok)

            # Default manager keeps operational mutations disabled.
            disabled_mgr = TransactionalConfigManager(_ClearInspector())
            with self.assertRaises(ConfigTransactionError):
                disabled_mgr.apply_plan(
                    snap, plan, state_dir=state_dir, dry_run_runner=lambda _p: True
                )

            mgr = TransactionalConfigManager(
                _ClearInspector(), operational_mutations_enabled=True
            )
            # Dry-run failure restores original sync_list cleanly.
            with self.assertRaises(ConfigTransactionError):
                mgr.apply_plan(
                    snap, plan, state_dir=state_dir, dry_run_runner=lambda _p: False
                )
            self.assertEqual(
                (conf_dir / "sync_list").read_text(encoding="utf-8"),
                "/Googlebook-Sync-Test/\n",
            )

            # Successful synthetic transaction creates backup and replaces sync_list.
            snap2 = capture_config_snapshot(conf_dir)
            backup = mgr.apply_plan(
                snap2, plan, state_dir=state_dir, dry_run_runner=lambda _p: True
            )
            self.assertTrue(backup.is_file())
            self.assertIn("/Projects 2027/", (conf_dir / "sync_list").read_text("utf-8"))

            # External modification detection blocks stale snapshot.
            with self.assertRaises(ConfigTransactionError):
                mgr.apply_plan(
                    snap2, plan, state_dir=state_dir, dry_run_runner=lambda _p: True
                )

    def test_discovery_rejects_untrusted_hosts_cycles_duplicates_and_bad_metadata(self) -> None:
        # Untrusted host in @odata.nextLink must be rejected.
        bad_host = PaginatedGraphDiscoveryAdapter(
            lambda _u: {"value": [], "@odata.nextLink": "https://evil.example/v1.0/next"}
        )
        with self.assertRaises(DiscoveryFailedError):
            bad_host.discover_folders()

        # Pagination cycle must be rejected.
        cycle = PaginatedGraphDiscoveryAdapter(
            lambda _u: {
                "value": [],
                "@odata.nextLink": "/v1.0/me/drive/root/children?$select=id,name,folder,parentReference,size",
            }
        )
        with self.assertRaises(DiscoveryFailedError):
            cycle.discover_folders()

        # Duplicate folder id must be rejected.
        dup = PaginatedGraphDiscoveryAdapter(
            lambda _u: {
                "value": [
                    {"id": "dup", "name": "A", "folder": {"childCount": 0}},
                    {"id": "dup", "name": "B", "folder": {"childCount": 0}},
                ]
            }
        )
        with self.assertRaises(DiscoveryFailedError):
            dup.discover_folders()

        # Special characters in folder_id are URL-encoded safely.
        seen_urls: list[str] = []
        def _fetcher(url: str) -> dict:
            seen_urls.append(url)
            if "root" in url:
                return {"value": [{"id": "id/with?special", "name": "Docs", "folder": {"childCount": 1}}]}
            return {"value": []}

        enc_snap = PaginatedGraphDiscoveryAdapter(_fetcher, verified_account_id="acct-1", verified_drive_id="drv-1", identity_verified=True).discover_folders()
        self.assertEqual(enc_snap.account_id, "acct-1")
        self.assertTrue(any("id%2Fwith%3Fspecial" in u for u in seen_urls))

    def test_selection_unknown_local_missing_rules_and_planner_authoritative_checks(self) -> None:
        snap = DiscoverySnapshot(
            nodes=(
                RemoteFolderNode("id-1", "Docs", "/Docs", "/", 0, 100),
            ),
            fetched_at=datetime.now(timezone.utc),
            source_kind="cached",
            is_complete=True,
            account_id="acct-1",
            drive_id="drv-1",
        )
        model = FolderSelectionModel(
            snapshot=snap,
            current_sync_paths={"/LegacyRule"},
            local_available_paths=None,
        )
        self.assertEqual(model.local_availability("/Docs"), LocalAvailability.UNKNOWN)
        self.assertEqual(model.unrepresented_current_rules(), ("/LegacyRule",))
        self.assertEqual(model.missing_pending_paths(), ("/LegacyRule",))

        # Cached inventory must not authorize operational changes.
        plan_cached = plan_sync_rules(
            snapshot=snap,
            current_rules=("/LegacyRule/",),
            selected_paths={"/LegacyRule", "/Docs"},
            require_authoritative_inventory=True,
        )
        self.assertFalse(plan_cached.ok)

        # Empty selection must be blocked (full-account hazard).
        plan_empty = plan_sync_rules(
            snapshot=_sample_snapshot(),
            current_rules=("/Googlebook-Sync-Test/",),
            selected_paths=set(),
        )
        self.assertFalse(plan_empty.ok)

        # Case collision and account mismatch must be rejected.
        plan_case = plan_sync_rules(
            snapshot=snap,
            current_rules=("/Docs/",),
            selected_paths={"/Docs", "/docs"},
            expected_account_id="acct-other",
        )
        self.assertFalse(plan_case.ok)
        self.assertTrue(any("case-colliding" in e.lower() for e in plan_case.errors))
        self.assertTrue(any("account" in e.lower() for e in plan_case.errors))

    def test_interrupted_transaction_recovery_and_competing_process_block(self) -> None:
        class _ClearInspector:
            def check_competing(self) -> ProcessCheckResult:
                return ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")

        class _BusyInspector:
            def check_competing(self) -> ProcessCheckResult:
                return ProcessCheckResult(ProcessCheckStatus.COMPETING_FOUND, "busy", (99,))

        with tempfile.TemporaryDirectory() as tmp:
            conf_dir = Path(tmp) / "conf"
            state_dir = Path(tmp) / "state"
            conf_dir.mkdir(mode=0o700)
            state_dir.mkdir(mode=0o700)
            (conf_dir / "config").write_text('sync_dir = "~/OneDrive-Personal"\n', encoding="utf-8")
            (conf_dir / "sync_list").write_text("/Googlebook-Sync-Test/\n", encoding="utf-8")
            snap = capture_config_snapshot(conf_dir)
            plan = plan_sync_rules(
                snapshot=_sample_snapshot(),
                current_rules=("/Googlebook-Sync-Test/",),
                selected_paths={"/Googlebook-Sync-Test", "/Projects 2027"},
            )

            busy_mgr = TransactionalConfigManager(
                operational_mutations_enabled=True,
                process_inspector=_BusyInspector(),
            )
            with self.assertRaises(ConfigTransactionError):
                busy_mgr.apply_plan(
                    snap, plan, state_dir=state_dir, dry_run_runner=lambda _p: True
                )

            # Simulate interrupted transaction with leftover tx-state.json & derived backup.
            tx_id = "20270101T120000Z-abcd1234"
            backup = state_dir / f"sync_list.bak.{tx_id}"
            backup.write_text("/Googlebook-Sync-Test/\n", encoding="utf-8")
            (conf_dir / "sync_list").write_text("/Corrupted/\n", encoding="utf-8")
            import hashlib, json as _json
            prop_sha = hashlib.sha256(b"/Corrupted/\n").hexdigest()
            (state_dir / "tx-state.json").write_text(
                _json.dumps(
                    {
                        "tx_id": tx_id,
                        "phase": "backup_created",
                        "original_sync_list_sha256": snap.sync_list_sha256,
                        "proposed_sync_list_sha256": prop_sha,
                    }
                ),
                encoding="utf-8",
            )
            mgr = TransactionalConfigManager(
                _ClearInspector(), operational_mutations_enabled=True
            )
            outcome = mgr.recover_interrupted_transaction(conf_dir, state_dir)
            self.assertTrue(outcome.recovered)
            self.assertTrue(outcome.config_restored)
            self.assertEqual(
                (conf_dir / "sync_list").read_text(encoding="utf-8"),
                "/Googlebook-Sync-Test/\n",
            )
            self.assertFalse((state_dir / "tx-state.json").exists())


if __name__ == "__main__":
    unittest.main()
