"""M2-C4 adversarial and integration tests for auth persistence, OAuth callbacks,
profile identity binding, network deadlines, shared exclusion, and recovery."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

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
    GraphTokenBundle,
    PrivateTokenStore,
    VerifiedAccountIdentity,
    generate_pkce_challenge,
)
from cloudthrum.core.oauth_callback import LoopbackOAuthListener
from cloudthrum.core.process_check import ProcessCheckResult, ProcessCheckStatus
from cloudthrum.core.profile import ProfileConfig
from cloudthrum.core.profile_identity import (
    IdentityTrustLevel,
    evaluate_profile_identity_status,
)
from cloudthrum.core.rule_planner import plan_sync_rules
from cloudthrum.core.state import MonitorState
from cloudthrum.core.workflow import (
    SelectiveSyncWorkflowCoordinator,
    compute_plan_digest,
)


class _ClearInspector:
    def check_competing(self) -> ProcessCheckResult:
        return ProcessCheckResult(status=ProcessCheckStatus.CLEAR, message="clear")


class _FakeBackend:
    def __init__(self) -> None:
        self._running = False

    def is_running(self) -> bool:
        return self._running

    def pid(self) -> int | None:
        return 12345 if self._running else None

    def start(self, executable: str, args: list[str]) -> None:
        self._running = True

    def terminate(self) -> None:
        self._running = False

    def kill(self) -> None:
        self._running = False


def _make_profile(tmp_path: Path) -> ProfileConfig:
    cfg = tmp_path / "config_dir"
    state = tmp_path / "state_dir"
    sync_dir = tmp_path / "sync_dir"
    cfg.mkdir()
    state.mkdir()
    sync_dir.mkdir()
    (cfg / "config").write_text(f'sync_dir = "{sync_dir}"\n', encoding="utf-8")
    (cfg / "sync_list").write_text("/Documents\n", encoding="utf-8")
    exe = tmp_path / "onedrive"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    return ProfileConfig(
        name="personal",
        display_name="Personal",
        config_dir=cfg,
        sync_dir=sync_dir,
        state_dir=state,
        lock_file=state / "cloudthrum.lock",
        log_file=state / "cloudthrum.log",
        backend_executable=str(exe),
    )


class M2C4AuthAndRecoveryTests(unittest.TestCase):
    def test_refresh_identity_mismatch_preserves_prior_credentials(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            store = PrivateTokenStore(Path(tmp))
            orig = GraphTokenBundle(
                access_token="old-at",
                refresh_token="old-rt",
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
                scope=("User.Read", "Files.Read"),
                identity=VerifiedAccountIdentity("acc-1", "drv-1", "user@example.com"),
            )
            store.save(orig)
            mgr = GraphAuthManager(
                "cid",
                store,
                http_requester=lambda _m, u, **_kw: (
                    {
                        "access_token": "new-at",
                        "refresh_token": "new-rt",
                        "expires_in": 3600,
                        "scope": "User.Read Files.Read",
                    }
                    if u.endswith("/token")
                    else {"id": "acc-OTHER", "userPrincipalName": "other@example.com"}
                    if u.endswith("/me")
                    else {"id": "drv-1", "driveType": "personal"}
                ),
            )
            with self.assertRaises(AuthError):
                mgr.refresh_if_needed(orig)
            loaded = store.load()
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.access_token, "old-at")
            self.assertEqual(loaded.identity.account_id, "acc-1")

    def test_cancel_before_persistence_and_disconnect_vs_late_refresh(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            store = PrivateTokenStore(Path(tmp))
            pkce = generate_pkce_challenge()
            cancel = threading.Event()

            def _http_with_cancel(_m: str, u: str, **_kw):
                if u.endswith("/token"):
                    return {
                        "access_token": "at-1",
                        "refresh_token": "rt-1",
                        "expires_in": 3600,
                        "scope": "User.Read Files.Read",
                    }
                if u.endswith("/me"):
                    return {"id": "a1", "userPrincipalName": "u@example.com"}
                # Simulate user cancelling right before persistence.
                cancel.set()
                return {"id": "d1", "driveType": "personal"}

            mgr = GraphAuthManager("cid", store, http_requester=_http_with_cancel)
            with self.assertRaises(AuthCancelledError):
                mgr.exchange_code_with_pkce("code-1", pkce, pkce.state, cancel_event=cancel)
            self.assertIsNone(store.load())

            # Now test disconnect racing with an in-flight refresh.
            orig = GraphTokenBundle(
                access_token="at-old",
                refresh_token="rt-old",
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
                scope=("User.Read", "Files.Read"),
                identity=VerifiedAccountIdentity("a1", "d1", "u@example.com"),
            )
            store.save(orig)
            entered_refresh = threading.Event()
            allow_refresh_finish = threading.Event()

            def _slow_refresh(_m: str, u: str, **_kw):
                if u.endswith("/token"):
                    entered_refresh.set()
                    allow_refresh_finish.wait(timeout=2.0)
                    return {
                        "access_token": "at-new",
                        "refresh_token": "rt-new",
                        "expires_in": 3600,
                        "scope": "User.Read Files.Read",
                    }
                if u.endswith("/me"):
                    return {"id": "a1", "userPrincipalName": "u@example.com"}
                return {"id": "d1", "driveType": "personal"}

            mgr2 = GraphAuthManager("cid", store, http_requester=_slow_refresh)
            errors: list[Exception] = []

            def _bg_refresh() -> None:
                try:
                    mgr2.refresh_if_needed(orig)
                except Exception as exc:
                    errors.append(exc)

            t = threading.Thread(target=_bg_refresh)
            t.start()
            self.assertTrue(entered_refresh.wait(timeout=2.0))
            mgr2.disconnect()
            allow_refresh_finish.set()
            t.join(timeout=2.0)
            self.assertTrue(errors and isinstance(errors[0], AuthCancelledError))
            self.assertIsNone(store.load())

    def test_token_store_interrupted_atomic_replace_and_malformed_json(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            state_dir.chmod(0o700)
            store = PrivateTokenStore(state_dir)
            # Unrelated temp file from another operation must NOT be deleted by save().
            other_tmp = state_dir / ".graph-discovery-auth.tmp.99999"
            other_tmp.write_text("partial", encoding="utf-8")

            bundle = GraphTokenBundle(
                access_token="at",
                refresh_token="rt",
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                scope=("User.Read", "Files.Read"),
                identity=VerifiedAccountIdentity("a1", "d1", "u@example.com"),
            )
            store.save(bundle)
            self.assertTrue(other_tmp.exists())
            self.assertIsNotNone(store.load())

            store._token_file.write_text("{not-valid-json", encoding="utf-8")
            with self.assertRaises(AuthError):
                store.load()

    def test_missing_or_excessive_granted_permissions_rejected(self) -> None:
        import tempfile

        for bad_scope in ("User.Read", "User.Read Files.ReadWrite", "User.Read Files.Read.All"):
            with tempfile.TemporaryDirectory() as tmp:
                store = PrivateTokenStore(Path(tmp))
                pkce = generate_pkce_challenge()
                mgr = GraphAuthManager(
                    "cid",
                    store,
                    http_requester=lambda _m, u, **_kw: {
                        "access_token": "t",
                        "refresh_token": "r",
                        "expires_in": 3600,
                        "scope": bad_scope,
                    },
                )
                with self.assertRaises(AuthError):
                    mgr.exchange_code_with_pkce("c", pkce, pkce.state)
                self.assertIsNone(store.load())

    def test_loopback_oauth_listener_rejects_invalid_duplicate_and_cancels(self) -> None:
        listener = LoopbackOAuthListener(expected_state="good-state")
        listener.start()
        redirect_uri = listener.redirect_uri
        try:
            self.assertTrue(redirect_uri.startswith("http://127.0.0.1:"))

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            # Wrong path -> 404.
            base = redirect_uri.rsplit("/", 1)[0]
            with self.assertRaises(urllib.error.HTTPError) as ctx1:
                opener.open(f"{base}/wrong?code=x&state=good-state", timeout=2.0)
            self.assertEqual(ctx1.exception.code, 404)

            # Wrong state -> 400.
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                opener.open(f"{redirect_uri}?code=x&state=bad-state", timeout=2.0)
            self.assertEqual(ctx2.exception.code, 400)

            # Valid callback -> 200 without credentials in HTML.
            with opener.open(
                f"{redirect_uri}?code=auth-code-123&state=good-state", timeout=2.0
            ) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read().decode("utf-8")
                self.assertNotIn("auth-code-123", body)

            # Duplicate callback -> 409.
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                opener.open(
                    f"{redirect_uri}?code=auth-code-999&state=good-state", timeout=2.0
                )
            self.assertEqual(ctx3.exception.code, 409)

            res = listener.wait_for_callback(timeout_seconds=1.0)
            self.assertEqual(res.code, "auth-code-123")
            self.assertEqual(res.state, "good-state")
        finally:
            listener.stop()

        # Cancellation and listener cleanup.
        listener2 = LoopbackOAuthListener(expected_state="cancel-state")
        listener2.start()
        cancel = threading.Event()
        cancel.set()
        cancel_res = listener2.wait_for_callback(timeout_seconds=5.0, cancel_event=cancel)
        self.assertFalse(cancel_res.ok)
        self.assertIn("cancelled", cancel_res.error.lower())
        listener2.stop()

    def test_profile_identity_distinction_and_unbound_readonly_discovery(self) -> None:
        identity = VerifiedAccountIdentity("acc-1", "drv-1", "u@example.com")
        unbound = evaluate_profile_identity_status(identity)
        self.assertEqual(unbound.backend_trust, IdentityTrustLevel.UNBOUND)
        self.assertIsNotNone(unbound.graph_identity)
        self.assertFalse(unbound.is_operationally_bound)

        owner_only = evaluate_profile_identity_status(
            identity, backend_drive_id="drv-1", backend_trust=IdentityTrustLevel.OWNER_CONFIRMED
        )
        self.assertFalse(owner_only.is_operationally_bound)

        verified = evaluate_profile_identity_status(
            identity, backend_drive_id="drv-1", backend_trust=IdentityTrustLevel.BACKEND_VERIFIED
        )
        self.assertTrue(verified.is_operationally_bound)

    def test_overall_network_deadline_enforced_across_retries(self) -> None:
        transport = UrllibGraphTransport(
            access_token_provider=lambda: "tok",
            timeout_seconds=0.5,
            max_retries=3,
        )
        past_deadline = time.monotonic() - 0.1
        with self.assertRaises(DiscoveryFailedError):
            transport.fetch_page(
                "https://graph.microsoft.com/v1.0/me/drive/root/children",
                deadline_monotonic=past_deadline,
            )

    def test_monitor_lock_rechecks_tx_marker_and_async_preflight(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            profile = _make_profile(Path(tmp))
            backend = _FakeBackend()
            ctrl = MonitorController(
                profile=profile,
                process_inspector=_ClearInspector(),
                backend=_FakeBackend(),
            )

            # Transaction marker created after begin_async_preflight, before finish.
            self.assertTrue(ctrl.begin_async_preflight())
            (profile.state_dir / "tx-state.json").write_text("{}", encoding="utf-8")
            pf = ctrl.run_preflight_checks()
            self.assertFalse(ctrl.finish_async_preflight(pf))
            self.assertEqual(ctrl.snapshot().state, MonitorState.FAILED)

    def test_validation_before_replacement_and_persistent_recovery_hold(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            profile = _make_profile(Path(tmp))
            cfg_snap = capture_config_snapshot(profile.config_dir)
            snap = DiscoverySnapshot(
                nodes=(
                    RemoteFolderNode("1", "Documents", "/Documents", None, True, 0),
                    RemoteFolderNode("2", "Photos", "/Photos", None, True, 0),
                ),
                fetched_at=datetime.now(timezone.utc),
                is_complete=True,
                source_kind="remote_live",
                account_id="a1",
                drive_id="d1",
                identity_verified=True,
            )
            plan = plan_sync_rules(
                snapshot=snap,
                current_rules=("/Documents",),
                selected_paths={"/Documents", "/Photos"},
                expected_config_sha256=cfg_snap.config_sha256,
                actual_config_sha256=cfg_snap.config_sha256,
                expected_sync_list_sha256=cfg_snap.sync_list_sha256,
                actual_sync_list_sha256=cfg_snap.sync_list_sha256,
                expected_account_id="a1",
                expected_drive_id="d1",
                require_authoritative_inventory=True,
            )
            tx = TransactionalConfigManager(_ClearInspector(), operational_mutations_enabled=True)

            # 1. Dry-run failure must happen BEFORE operational sync_list is replaced.
            with self.assertRaises(ConfigTransactionError):
                tx.apply_plan(
                    cfg_snap,
                    plan,
                    profile.state_dir,
                    dry_run_runner=lambda p: p.name.startswith(".sync_list.tmp") and False,
                )
            self.assertEqual((profile.config_dir / "sync_list").read_text(encoding="utf-8"), "/Documents\n")
            self.assertFalse((profile.state_dir / "tx-state.json").exists())

            # 2. Ambiguous resync leaves persistent hold even after restoring sync_list.
            with self.assertRaises(ConfigTransactionError):
                tx.apply_plan(
                    cfg_snap,
                    plan,
                    profile.state_dir,
                    dry_run_runner=lambda _p: True,
                    resync_runner=lambda _p: False,
                )
            rec = tx.recover_interrupted_transaction(profile.config_dir, profile.state_dir)
            self.assertTrue(rec.config_restored)
            self.assertEqual((profile.config_dir / "sync_list").read_text(encoding="utf-8"), "/Documents\n")
            # tx-state.json MUST remain in config_restored_verification_pending!
            self.assertTrue((profile.state_dir / "tx-state.json").exists())

            ctrl = MonitorController(
                profile=profile,
                process_inspector=_ClearInspector(),
                backend=_FakeBackend(),
            )
            self.assertFalse(ctrl.preflight_and_start())

            # Operational recovery resolution remains disabled even with nonempty evidence string.
            with self.assertRaises(ConfigTransactionError):
                tx.resolve_verified_recovery(
                    profile.config_dir, profile.state_dir, "owner-verified-clean"
                )
            self.assertTrue((profile.state_dir / "tx-state.json").exists())

    def test_confirmation_bound_to_exact_reviewed_plan_digest(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            profile = _make_profile(Path(tmp))
            snap = DiscoverySnapshot(
                nodes=(
                    RemoteFolderNode("1", "Documents", "/Documents", None, True, 0),
                    RemoteFolderNode("2", "Photos", "/Photos", None, True, 0),
                ),
                fetched_at=datetime.now(timezone.utc),
                is_complete=True,
                source_kind="remote_live",
                account_id="a1",
                drive_id="d1",
                identity_verified=True,
            )
            ctrl = MonitorController(
                profile=profile,
                process_inspector=_ClearInspector(),
                backend=_FakeBackend(),
            )
            coord = SelectiveSyncWorkflowCoordinator(
                controller=ctrl,
                discovery_provider=PaginatedGraphDiscoveryAdapter(
                    page_fetcher=lambda _u: {
                        "value": [
                            {"id": "1", "name": "Documents", "folder": {"childCount": 0}},
                            {"id": "2", "name": "Photos", "folder": {"childCount": 0}},
                        ]
                    },
                    verified_account_id="a1",
                    verified_drive_id="d1",
                    identity_verified=True,
                ),
                process_inspector=_ClearInspector(),
                operational_mutations_enabled=True,
            )
            res = coord.execute_synthetic_workflow(
                selected_paths={"/Documents", "/Photos"},
                confirmed=True,
                expected_account_id="a1",
                expected_drive_id="d1",
                isolated_dry_run=lambda _d: True,
                resync_runner=lambda _p: True,
                confirmed_plan_digest="stale-or-mismatched-digest",
            )
            self.assertFalse(res.ok)
            self.assertIn("digest mismatch", res.message.lower())

            # Matching digest succeeds.
            cfg_snap = capture_config_snapshot(profile.config_dir)
            expected_plan = plan_sync_rules(
                snapshot=snap,
                current_rules=("/Documents",),
                selected_paths={"/Documents", "/Photos"},
                expected_config_sha256=cfg_snap.config_sha256,
                actual_config_sha256=cfg_snap.config_sha256,
                expected_sync_list_sha256=cfg_snap.sync_list_sha256,
                actual_sync_list_sha256=cfg_snap.sync_list_sha256,
                expected_account_id="a1",
                expected_drive_id="d1",
                require_authoritative_inventory=True,
            )
            good_digest = compute_plan_digest(expected_plan, cfg_snap, "a1", "d1")
            res_ok = coord.execute_synthetic_workflow(
                selected_paths={"/Documents", "/Photos"},
                confirmed=True,
                expected_account_id="a1",
                expected_drive_id="d1",
                isolated_dry_run=lambda _d: True,
                resync_runner=lambda _p: True,
                confirmed_plan_digest=good_digest,
            )
            self.assertTrue(res_ok.ok)
            self.assertTrue(res_ok.resumed_monitoring)

    def test_token_store_rejects_malformed_schema_bad_scopes_and_naive_timestamps(self) -> None:
        import tempfile

        base_payload = {
            "access_token": "at",
            "refresh_token": "rt",
            "expires_at": datetime.now(timezone.utc).isoformat(),
            "scope": ["User.Read", "Files.Read"],
            "identity": {
                "account_id": "a1",
                "drive_id": "d1",
                "user_principal_name": "u@example.com",
                "drive_type": "personal",
            },
        }
        bad_cases = [
            {**base_payload, "access_token": ""},
            {**base_payload, "refresh_token": "   "},
            {**base_payload, "expires_at": "2027-01-01T12:00:00"},  # naive timestamp
            {**base_payload, "scope": ["User.Read"]},  # missing Files.Read
            {**base_payload, "scope": ["User.Read", "Files.ReadWrite"]},  # excessive
            {**base_payload, "identity": {**base_payload["identity"], "drive_id": ""}},
        ]
        for payload in bad_cases:
            with tempfile.TemporaryDirectory() as tmp:
                state_dir = Path(tmp)
                state_dir.chmod(0o700)
                store = PrivateTokenStore(state_dir)
                store.token_file.write_text(json.dumps(payload), encoding="utf-8")
                store.token_file.chmod(0o600)
                with self.assertRaises(AuthError):
                    store.load()

    def test_token_store_rejects_unsafe_fs_objects_and_is_thread_safe(self) -> None:
        import tempfile

        bundle = GraphTokenBundle(
            access_token="at",
            refresh_token="rt",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            scope=("User.Read", "Files.Read"),
            identity=VerifiedAccountIdentity("a1", "d1", "u@example.com"),
        )
        # 1. Unsafe permissions (0o644), symlink, and hardlink rejected.
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            state_dir.chmod(0o700)
            store = PrivateTokenStore(state_dir)
            store.save(bundle)
            store.token_file.chmod(0o644)
            with self.assertRaises(AuthError):
                store.load()

            store.token_file.chmod(0o600)
            hardlink = state_dir / "hardlink.json"
            os.link(store.token_file, hardlink)
            with self.assertRaises(AuthError):
                store.load()
            hardlink.unlink()

            store.token_file.unlink()
            target = state_dir / "real.json"
            target.write_text("{}", encoding="utf-8")
            os.symlink(target, store.token_file)
            with self.assertRaises(AuthError):
                store.load()

        # 2. Concurrent save/load operations remain serialized and error-free.
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            state_dir.chmod(0o700)
            store = PrivateTokenStore(state_dir)
            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                try:
                    for _ in range(10):
                        b = GraphTokenBundle(
                            access_token=f"at-{idx}",
                            refresh_token=f"rt-{idx}",
                            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                            scope=("User.Read", "Files.Read"),
                            identity=VerifiedAccountIdentity("a1", "d1", "u@example.com"),
                        )
                        store.save(b)
                        loaded = store.load()
                        if loaded is None:
                            raise AssertionError("Expected persisted token during concurrent load")
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(errors, [])

    def test_recovery_requires_operational_auth_and_rejects_unknown_phase(self) -> None:
        import hashlib
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            profile = _make_profile(Path(tmp))
            tx_id = "20270101T120000Z-abcd1234"
            orig_bytes = (profile.config_dir / "sync_list").read_bytes()
            orig_sha = hashlib.sha256(orig_bytes).hexdigest()
            (profile.state_dir / f"sync_list.bak.{tx_id}").write_bytes(orig_bytes)
            tx_file = profile.state_dir / "tx-state.json"
            tx_file.write_text(
                json.dumps(
                    {
                        "tx_id": tx_id,
                        "phase": "unknown_tampered_phase",
                        "original_sync_list_sha256": orig_sha,
                        "proposed_sync_list_sha256": orig_sha,
                    }
                ),
                encoding="utf-8",
            )

            # Read-only manager (operational_mutations_enabled=False) cannot recover.
            ro_tx = TransactionalConfigManager(_ClearInspector(), operational_mutations_enabled=False)
            with self.assertRaises(ConfigTransactionError):
                ro_tx.recover_interrupted_transaction(profile.config_dir, profile.state_dir)
            self.assertTrue(tx_file.exists())

            # Unknown phase is rejected and preserves tx-state.json.
            op_tx = TransactionalConfigManager(_ClearInspector(), operational_mutations_enabled=True)
            with self.assertRaises(ConfigTransactionError):
                op_tx.recover_interrupted_transaction(profile.config_dir, profile.state_dir)
            self.assertTrue(tx_file.exists())


if __name__ == "__main__":
    unittest.main()
