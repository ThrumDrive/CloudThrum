"""Portable tests for M2-C3 Graph auth, transport, shared exclusion, and E2E workflow."""

from __future__ import annotations

import hashlib
import json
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
from cloudthrum.core.controller import MonitorController
from cloudthrum.core.discovery import (
    DiscoveryFailedError,
    DiscoverySnapshot,
    PaginatedGraphDiscoveryAdapter,
    RemoteFolderNode,
    UrllibGraphTransport,
)
from cloudthrum.core.graph_auth import (
    AuthCancelledError,
    AuthError,
    GraphAuthManager,
    PrivateTokenStore,
    build_authorize_url,
    generate_pkce_challenge,
    reconcile_graph_identity_with_profile,
)
from cloudthrum.core.process_check import ProcessCheckResult, ProcessCheckStatus
from cloudthrum.core.profile import default_personal_profile
from cloudthrum.core.rule_planner import plan_sync_rules
from cloudthrum.core.state import MonitorState
from cloudthrum.core.workflow import SelectiveSyncWorkflowCoordinator


class _ClearInspector:
    def check_competing(self) -> ProcessCheckResult:
        return ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")


class _BusyInspector:
    def check_competing(self) -> ProcessCheckResult:
        return ProcessCheckResult(ProcessCheckStatus.COMPETING_FOUND, "busy", (42,))


class _FakeBackend:
    def __init__(self) -> None:
        self._running = False
        self._pid: int | None = None

    def start(self, executable: str, args: list[str]) -> None:
        self._running = True
        self._pid = 4242

    def terminate(self) -> None:
        self._running = False
        self._pid = None

    def is_running(self) -> bool:
        return self._running

    def pid(self) -> int | None:
        return self._pid


class M2C3AuthAndWorkflowTests(unittest.TestCase):
    def test_pkce_auth_exchange_identity_verification_refresh_and_disconnect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = PrivateTokenStore(state_dir)
            pkce = generate_pkce_challenge()
            url = build_authorize_url("pub-client-123", pkce)
            self.assertIn("code_challenge_method=S256", url)
            self.assertIn("Files.Read", url)

            acct_id = "acct-1"

            def _http(method: str, req_url: str, headers=None, form_data=None) -> dict:
                if req_url.endswith("/token"):
                    return {
                        "access_token": "tok-1",
                        "refresh_token": "ref-1",
                        "expires_in": 3600,
                        "scope": "Files.Read User.Read offline_access",
                    }
                if req_url.endswith("/me"):
                    return {"id": acct_id, "userPrincipalName": "user@example.com"}
                if req_url.endswith("/me/drive"):
                    return {"id": "drv-1", "driveType": "personal"}
                raise AssertionError(f"Unexpected URL: {req_url}")

            mgr = GraphAuthManager("pub-client-123", store, http_requester=_http)

            # State mismatch must be rejected.
            with self.assertRaises(AuthError):
                mgr.exchange_code_with_pkce("code-1", pkce, returned_state="wrong")

            bundle = mgr.exchange_code_with_pkce("code-1", pkce, returned_state=pkce.state)
            self.assertEqual(bundle.identity.account_id, "acct-1")
            self.assertEqual(bundle.identity.drive_id, "drv-1")
            self.assertIsNotNone(store.load())

            # Refresh detects account switch.
            acct_id = "acct-other"
            expired = type(bundle)(
                access_token=bundle.access_token,
                refresh_token=bundle.refresh_token,
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=10),
                scope=bundle.scope,
                identity=bundle.identity,
            )
            with self.assertRaises(AuthError):
                mgr.refresh_if_needed(expired)

            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(AuthCancelledError):
                mgr.refresh_if_needed(expired, cancel_event=cancel)

            mgr.disconnect()
            self.assertIsNone(store.load())

    def test_account_and_drive_reconciliation_rejects_mismatches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PrivateTokenStore(Path(tmp) / "state")
            pkce = generate_pkce_challenge()
            mgr = GraphAuthManager(
                "cid",
                store,
                http_requester=lambda _m, u, **_kw: (
                    {"access_token": "t", "refresh_token": "r", "expires_in": 3600, "scope": "User.Read Files.Read offline_access"}
                    if u.endswith("/token")
                    else {"id": "a1", "userPrincipalName": "u@e"}
                    if u.endswith("/me")
                    else {"id": "d1", "driveType": "personal"}
                ),
            )
            bundle = mgr.exchange_code_with_pkce("c", pkce, pkce.state)
            self.assertFalse(reconcile_graph_identity_with_profile(bundle.identity, None, "d1")[0])
            self.assertFalse(reconcile_graph_identity_with_profile(bundle.identity, "a2", "d1")[0])
            self.assertFalse(reconcile_graph_identity_with_profile(bundle.identity, "a1", "d2")[0])
            self.assertTrue(reconcile_graph_identity_with_profile(bundle.identity, "a1", "d1")[0])

    def test_discovery_preserves_spaces_rejects_missing_child_count_and_untrusted_transport(self) -> None:
        # Exact leading/trailing spaces preserved.
        snap = PaginatedGraphDiscoveryAdapter(
            lambda _u: {
                "value": [
                    {"id": "id 1", "name": " Reports ", "folder": {"childCount": 0}, "size": 100}
                ]
            },
            verified_account_id="a1",
            verified_drive_id="d1",
            identity_verified=True,
        ).discover_folders()
        self.assertEqual(snap.nodes[0].name, " Reports ")
        self.assertEqual(snap.nodes[0].path, "/ Reports ")
        self.assertTrue(snap.is_authoritative)

        # Missing childCount must fail closed.
        with self.assertRaises(DiscoveryFailedError):
            PaginatedGraphDiscoveryAdapter(
                lambda _u: {"value": [{"id": "id1", "name": "Docs", "folder": {}}]}
            ).discover_folders()

        # UrllibGraphTransport blocks untrusted hosts before network access.
        transport = UrllibGraphTransport(lambda: "tok")
        with self.assertRaises(DiscoveryFailedError):
            transport.fetch_page("https://evil.example/v1.0/me/drive")

    def test_planner_rejects_unsupported_existing_rules_and_distinguishes_local_download(self) -> None:
        snap = DiscoverySnapshot(
            nodes=(
                RemoteFolderNode("1", "A", "/A", "/", 0, 1000),
                RemoteFolderNode("2", "B", "/B", "/", 0, 2000),
            ),
            fetched_at=datetime.now(timezone.utc),
            source_kind="remote_live",
            is_complete=True,
            account_id="a1",
            drive_id="d1",
            identity_verified=True,
        )
        # Unsupported existing rule must not be silently normalized/discarded.
        bad = plan_sync_rules(
            snapshot=snap,
            current_rules=("!/legacy-exclude", "/A/"),
            selected_paths={"/A"},
        )
        self.assertFalse(bad.ok)
        self.assertTrue(any("unsupported rule" in e.lower() for e in bad.errors))

        # Local availability distinguishes remote_folder_bytes vs estimated_additional_download_bytes.
        good = plan_sync_rules(
            snapshot=snap,
            current_rules=("/A/",),
            selected_paths={"/A", "/B"},
            local_available_paths={"/A", "/B"},
            expected_config_sha256="c",
            actual_config_sha256="c",
            expected_sync_list_sha256="s",
            actual_sync_list_sha256="s",
            expected_account_id="a1",
            expected_drive_id="d1",
            require_authoritative_inventory=True,
        )
        self.assertTrue(good.ok, good.errors)
        self.assertEqual(good.remote_folder_bytes, 2000)
        self.assertEqual(good.estimated_additional_download_bytes, 0)

    def test_monitor_startup_vs_transaction_race_and_unresolved_tx_blocks_monitor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            conf = home / ".config" / "onedrive-personal"
            conf.mkdir(parents=True)
            sync_dir = home / "OneDrive-Personal"
            (conf / "config").write_text(f'sync_dir = "{sync_dir}"\n', encoding="utf-8")
            (conf / "sync_list").write_text("/Googlebook-Sync-Test/\n", encoding="utf-8")
            exe = home / "onedrive"
            exe.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(exe, 0o755)

            profile = default_personal_profile(home=home, executable_resolver=lambda _n: str(exe))
            profile.state_dir.mkdir(mode=0o700, parents=True)

            # Unresolved tx-state.json blocks automatic monitor startup.
            (profile.state_dir / "tx-state.json").write_text("{}", encoding="utf-8")
            ctrl = MonitorController(profile, _ClearInspector(), _FakeBackend())
            self.assertFalse(ctrl.preflight_and_start())
            self.assertEqual(ctrl.snapshot().state, MonitorState.FAILED)
            (profile.state_dir / "tx-state.json").unlink()

            # Active monitor holds shared op lock and blocks transaction manager.
            ctrl2 = MonitorController(profile, _ClearInspector(), _FakeBackend())
            self.assertTrue(ctrl2.preflight_and_start())
            tx_mgr = TransactionalConfigManager(_ClearInspector(), operational_mutations_enabled=True)
            snap_cfg = capture_config_snapshot(conf)
            plan = plan_sync_rules(
                snapshot=DiscoverySnapshot(
                    (RemoteFolderNode("1", "Googlebook-Sync-Test", "/Googlebook-Sync-Test", "/", 0, 10),),
                    datetime.now(timezone.utc),
                    "remote_live",
                    True,
                    "a1",
                    "d1",
                    True,
                ),
                current_rules=("/Googlebook-Sync-Test/",),
                selected_paths={"/Googlebook-Sync-Test"},
            )
            with self.assertRaises(ConfigTransactionError):
                tx_mgr.apply_plan(snap_cfg, plan, profile.state_dir, dry_run_runner=lambda _p: True)
            ctrl2.request_stop()
            ctrl2._backend.terminate()
            ctrl2.on_backend_finished(0, False)
            ctrl2.close_logger()

    def test_recovery_rejects_foreign_backup_external_mod_and_competing_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            conf = base / "conf"
            state = base / "state"
            conf.mkdir(mode=0o700)
            state.mkdir(mode=0o700)
            (conf / "config").write_text("sync_dir = ~/OneDrive\n", encoding="utf-8")
            (conf / "sync_list").write_text("/Orig/\n", encoding="utf-8")
            orig_sha = hashlib.sha256(b"/Orig/\n").hexdigest()
            prop_sha = hashlib.sha256(b"/Prop/\n").hexdigest()

            tx_id = "20270101T120000Z-deadbeef"
            foreign_bak = base / "foreign-backup.txt"
            foreign_bak.write_text("foreign", encoding="utf-8")

            # Competing backend must block recovery.
            (state / "tx-state.json").write_text(
                json.dumps(
                    {
                        "tx_id": tx_id,
                        "phase": "replaced",
                        "backup_path": str(foreign_bak),
                        "original_sync_list_sha256": orig_sha,
                        "proposed_sync_list_sha256": prop_sha,
                    }
                ),
                encoding="utf-8",
            )
            busy_mgr = TransactionalConfigManager(_BusyInspector(), operational_mutations_enabled=True)
            with self.assertRaises(ConfigTransactionError):
                busy_mgr.recover_interrupted_transaction(conf, state)

            # Without derived backup in state_dir, recovery must refuse (never trusts foreign_bak).
            mgr = TransactionalConfigManager(_ClearInspector(), operational_mutations_enabled=True)
            with self.assertRaises(ConfigTransactionError):
                mgr.recover_interrupted_transaction(conf, state)

            # Create derived backup in state_dir, but externally modify sync_list -> refuse.
            derived_bak = state / f"sync_list.bak.{tx_id}"
            derived_bak.write_bytes(b"/Orig/\n")
            (conf / "sync_list").write_bytes(b"/ExternallyEdited/\n")
            with self.assertRaises(ConfigTransactionError):
                mgr.recover_interrupted_transaction(conf, state)

            # Valid proposed sync_list recovers cleanly to original bytes.
            (conf / "sync_list").write_bytes(b"/Prop/\n")
            outcome = mgr.recover_interrupted_transaction(conf, state)
            self.assertTrue(outcome.recovered)
            self.assertEqual((conf / "sync_list").read_bytes(), b"/Orig/\n")

    def test_end_to_end_synthetic_workflow_success_and_ambiguous_resync_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            conf = home / ".config" / "onedrive-personal"
            conf.mkdir(parents=True)
            sync_dir = home / "OneDrive-Personal"
            (conf / "config").write_text(f'sync_dir = "{sync_dir}"\n', encoding="utf-8")
            (conf / "sync_list").write_text("/Googlebook-Sync-Test/\n", encoding="utf-8")
            exe = home / "onedrive"
            exe.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(exe, 0o755)

            profile = default_personal_profile(home=home, executable_resolver=lambda _n: str(exe))
            backend = _FakeBackend()
            ctrl = MonitorController(profile, _ClearInspector(), backend)
            self.assertTrue(ctrl.preflight_and_start())

            snap = DiscoverySnapshot(
                nodes=(
                    RemoteFolderNode("1", "Googlebook-Sync-Test", "/Googlebook-Sync-Test", "/", 0, 100),
                    RemoteFolderNode("2", "Projects", "/Projects", "/", 0, 500),
                ),
                fetched_at=datetime.now(timezone.utc),
                source_kind="remote_live",
                is_complete=True,
                account_id="acct-1",
                drive_id="drv-1",
                identity_verified=True,
            )

            class _LiveFixture:
                def discover_folders(self, cancel_event=None, on_progress=None):
                    return snap

            coordinator = SelectiveSyncWorkflowCoordinator(
                controller=ctrl,
                discovery_provider=_LiveFixture(),
                process_inspector=_ClearInspector(),
                operational_mutations_enabled=True,
            )

            def _stop_waiter() -> bool:
                backend.terminate()
                ctrl.on_backend_finished(0, False)
                return True

            res = coordinator.execute_synthetic_workflow(
                selected_paths={"/Googlebook-Sync-Test", "/Projects"},
                confirmed=True,
                expected_account_id="acct-1",
                expected_drive_id="drv-1",
                isolated_dry_run=lambda tmp_conf: (tmp_conf / "sync_list").is_file(),
                resync_runner=lambda _sl: True,
                stop_waiter=_stop_waiter,
            )
            self.assertTrue(res.ok, res.message)
            self.assertTrue(res.resumed_monitoring)
            self.assertIn("/Projects/", (conf / "sync_list").read_text("utf-8"))
            ctrl.request_stop()
            _stop_waiter()

            # Ambiguous resync exception must NOT auto-resume monitoring and preserves tx-state.json.
            def _boom_resync(_sl: Path) -> bool:
                raise RuntimeError("resync crashed mid-flight")

            res_fail = coordinator.execute_synthetic_workflow(
                selected_paths={"/Googlebook-Sync-Test"},
                confirmed=True,
                expected_account_id="acct-1",
                expected_drive_id="drv-1",
                isolated_dry_run=lambda _tmp_conf: True,
                resync_runner=_boom_resync,
                stop_waiter=_stop_waiter,
            )
            self.assertFalse(res_fail.ok)
            self.assertFalse(res_fail.resumed_monitoring)
            self.assertTrue((profile.state_dir / "tx-state.json").is_file())
            ctrl.close_logger()


if __name__ == "__main__":
    unittest.main()
