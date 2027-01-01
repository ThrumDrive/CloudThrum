"""Qt tests for M2 SelectiveSyncDialog and CloudThrumWindow folder entry point."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from cloudthrum.core.controller import MonitorController
from cloudthrum.core.discovery import (
    DiscoveryCancelledError,
    DiscoverySnapshot,
    FixtureDiscoveryProvider,
    RemoteFolderNode,
)
from cloudthrum.core.process_check import ProcessCheckResult, ProcessCheckStatus
from cloudthrum.core.profile import default_personal_profile
from cloudthrum.qt.main_window import CloudThrumWindow
from cloudthrum.qt.process_adapter import QtBackendProcess
from cloudthrum.qt.selective_sync_dialog import (
    SelectiveSyncDialog,
    WorkflowStage,
    format_storage_bytes,
)


class _ClearInspector:
    def check_competing(self) -> ProcessCheckResult:
        return ProcessCheckResult(ProcessCheckStatus.CLEAR, "clear")


class M2DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_dialog_tree_selection_filter_preview_and_apply_disabled(self) -> None:
        snap = DiscoverySnapshot(
            nodes=(
                RemoteFolderNode("id-1", "Googlebook-Sync-Test", "/Googlebook-Sync-Test", "/", 0, 1024),
                RemoteFolderNode("id-2", "Projects", "/Projects", "/", 1, 2048),
                RemoteFolderNode("id-3", "Sub", "/Projects/Sub", "/Projects", 0, 512),
            ),
            fetched_at=datetime.now(timezone.utc),
            source_kind="synthetic",
            is_complete=True,
        )
        dialog = SelectiveSyncDialog(
            discovery_provider=FixtureDiscoveryProvider(snap),
            current_rules=("/Googlebook-Sync-Test/",),
            local_available_paths=("/Googlebook-Sync-Test",),
            operational_apply_enabled=False,
        )
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not dialog.refresh_button.isEnabled():
                self._app.processEvents()
                time.sleep(0.02)
            self.assertFalse(dialog.apply_button.isEnabled())
            self.assertIn("/Googlebook-Sync-Test/", dialog.preview_box.toPlainText())
            dialog.search_input.setText("Sub")
            self._app.processEvents()
            dialog.discard_changes()
            self.assertFalse(dialog.apply_button.isEnabled())
        finally:
            dialog.close()

    def test_async_discovery_cancellation_and_human_readable_preview(self) -> None:
        self.assertEqual(format_storage_bytes(None), "Unknown")
        self.assertEqual(format_storage_bytes(2048), "2.0 KB")

        entered = threading.Event()

        class _SlowProvider:
            def discover_folders(self, cancel_event=None, on_progress=None):
                entered.set()
                while cancel_event is not None and not cancel_event.is_set():
                    time.sleep(0.02)
                raise DiscoveryCancelledError("cancelled")

        dialog = SelectiveSyncDialog(
            discovery_provider=_SlowProvider(),
            current_rules=("/Googlebook-Sync-Test/",),
            local_available_paths=None,
        )
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not entered.is_set():
                self._app.processEvents()
                time.sleep(0.02)
            self.assertTrue(entered.is_set())
            dialog.cancel_discovery()
            self._app.processEvents()
            self.assertTrue(dialog.refresh_button.isEnabled())
            self.assertIn("cancelled", dialog.source_label.text().lower())
        finally:
            dialog.close()

    def test_workflow_stages_and_auth_required_banner(self) -> None:
        dialog = SelectiveSyncDialog(
            discovery_provider=None,
            current_rules=("/Googlebook-Sync-Test/",),
        )
        try:
            self.assertIn(
                "authorization required", dialog.stage_label.text().lower()
            )
            self.assertIn("remains connected", dialog.source_label.text().lower())
            dialog.set_workflow_stage(WorkflowStage.RECOVERY_REQUIRED)
            self.assertEqual(
                dialog.stage_label.text(), WorkflowStage.RECOVERY_REQUIRED.value
            )
        finally:
            dialog.close()

    def test_main_window_has_manage_folders_button(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            conf = home / ".config" / "onedrive-personal"
            conf.mkdir(parents=True)
            (conf / "config").write_text(
                f'sync_dir = "{home / "OneDrive-Personal"}"\n', encoding="utf-8"
            )
            (conf / "sync_list").write_text("/Googlebook-Sync-Test/\n", encoding="utf-8")
            profile = default_personal_profile(home=home, executable_resolver=lambda _n: None)
            ctrl = MonitorController(
                profile=profile,
                process_inspector=_ClearInspector(),
                backend=QtBackendProcess(),
            )
            window = CloudThrumWindow(ctrl, auto_start=False)
            try:
                self.assertEqual(window.manage_folders_button.text(), "Manage folders...")
            finally:
                window.close()

    def test_interactive_oauth_discovery_and_disconnect_workflow(self) -> None:
        import tempfile
        import time
        import urllib.request
        from pathlib import Path
        from PyQt6.QtWidgets import QApplication
        from cloudthrum.core.graph_auth import GraphAuthManager, PrivateTokenStore
        from cloudthrum.qt.selective_sync_dialog import SelectiveSyncDialog

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(mode=0o700)
            store = PrivateTokenStore(state_dir)
            auth_mgr = GraphAuthManager(
                client_id="synthetic-client-id",
                token_store=store,
                http_requester=lambda _m, u, **_kw: (
                    {
                        "access_token": "tok-qt",
                        "refresh_token": "ref-qt",
                        "expires_in": 3600,
                        "scope": "User.Read Files.Read offline_access",
                    }
                    if u.endswith("/token")
                    else {"id": "acc-qt", "userPrincipalName": "qt@example.com"}
                    if u.endswith("/me")
                    else {"id": "drv-qt", "driveType": "personal"}
                ),
            )

            class _FakeTransport:
                def __init__(self, _token_fn) -> None:
                    pass

                def fetch_page(self, _url: str, **_kw):
                    return {
                        "value": [
                            {"id": "f1", "name": "Documents", "folder": {"childCount": 0}},
                        ]
                    }

            opened_urls: list[str] = []

            def _simulate_browser(url: str) -> bool:
                opened_urls.append(url)
                from urllib.parse import parse_qs, urlparse

                qs = parse_qs(urlparse(url).query)
                redirect_uri = qs["redirect_uri"][0]
                state = qs["state"][0]
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                opener.open(f"{redirect_uri}?code=qt-code&state={state}", timeout=2.0).read()
                return True

            dialog = SelectiveSyncDialog(
                current_rules=("/Documents",),
                state_dir=state_dir,
                auth_manager=auth_mgr,
                client_id="synthetic-client-id",
                url_opener=_simulate_browser,
                transport_factory=_FakeTransport,
            )
            auth_outcomes: list[tuple[object, str]] = []
            disc_outcomes: list[tuple[object, str]] = []
            dialog._auth_done.connect(lambda _g, ident, err: auth_outcomes.append((ident, err)))
            dialog._discovery_done.connect(lambda _g, snap, err: disc_outcomes.append((snap, err)))

            try:
                dialog.connect_microsoft_account()

                auth_deadline = time.monotonic() + 5.0
                while not auth_outcomes and time.monotonic() < auth_deadline:
                    app.processEvents()
                    time.sleep(0.01)
                self.assertTrue(auth_outcomes, "Timed out waiting for authentication completion.")
                auth_ident, auth_err = auth_outcomes[0]
                self.assertEqual(auth_err, "")
                self.assertIsNotNone(auth_ident)

                disc_deadline = time.monotonic() + 5.0
                while not disc_outcomes and time.monotonic() < disc_deadline:
                    app.processEvents()
                    time.sleep(0.01)
                self.assertTrue(disc_outcomes, "Timed out waiting for folder discovery completion.")
                disc_snap, disc_err = disc_outcomes[0]
                self.assertEqual(disc_err, "")
                self.assertIsNotNone(disc_snap)

                self.assertEqual(len(opened_urls), 1)
                self.assertIn("qt@example.com", dialog.account_label.text())
                self.assertIn("drv-qt", dialog.account_label.text())
                self.assertIn("Unbound", dialog.account_label.text())
                self.assertEqual(dialog.tree.topLevelItemCount(), 1)
                self.assertEqual(dialog.tree.topLevelItem(0).text(0), "Documents")
                persisted = store.load()
                self.assertIsNotNone(persisted)
                self.assertEqual(persisted.identity.user_principal_name, "qt@example.com")
                self.assertFalse(dialog.apply_button.isEnabled())

                dialog.disconnect_microsoft_account()
                self.assertIsNone(store.load())
                self.assertEqual(dialog.tree.topLevelItemCount(), 0)
                self.assertIn("Not connected", dialog.account_label.text())
                self.assertIn("/Documents", dialog.preview_box.toPlainText())
            finally:
                dialog.close()

    def test_interactive_oauth_worker_failure_stays_disconnected(self) -> None:
        import tempfile
        import time
        import urllib.request
        from pathlib import Path
        from PyQt6.QtWidgets import QApplication
        from cloudthrum.core.graph_auth import GraphAuthManager, PrivateTokenStore
        from cloudthrum.qt.selective_sync_dialog import SelectiveSyncDialog

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(mode=0o700)
            store = PrivateTokenStore(state_dir)
            auth_mgr = GraphAuthManager(
                client_id="synthetic-client-id",
                token_store=store,
                http_requester=lambda _m, _u, **_kw: (_ for _ in ()).throw(
                    RuntimeError("synthetic token failure")
                ),
            )

            def _simulate_browser(url: str) -> bool:
                from urllib.parse import parse_qs, urlparse

                qs = parse_qs(urlparse(url).query)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                opener.open(
                    f"{qs['redirect_uri'][0]}?code=qt-code&state={qs['state'][0]}",
                    timeout=2.0,
                ).read()
                return True

            dialog = SelectiveSyncDialog(
                current_rules=("/Documents",),
                state_dir=state_dir,
                auth_manager=auth_mgr,
                client_id="synthetic-client-id",
                url_opener=_simulate_browser,
            )
            auth_outcomes: list[tuple[object, str]] = []
            dialog._auth_done.connect(lambda _g, ident, err: auth_outcomes.append((ident, err)))
            try:
                dialog.connect_microsoft_account()
                deadline = time.monotonic() + 5.0
                while not auth_outcomes and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.01)
                self.assertTrue(auth_outcomes, "Timed out waiting for failed auth worker.")
                ident, err = auth_outcomes[0]
                self.assertIsNone(ident)
                self.assertIn("synthetic token failure", err)
                self.assertIn("Not connected", dialog.account_label.text())
                self.assertIsNone(store.load())
                self.assertFalse(dialog.apply_button.isEnabled())
            finally:
                dialog.close()

    def test_readonly_qualification_entry_point_does_not_start_backend_or_lock(self) -> None:
        import tempfile
        from pathlib import Path
        from cloudthrum.app import build_readonly_qualification_dialog

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            state_dir = Path(tmp) / "state"
            cfg_dir.mkdir()
            state_dir.mkdir(mode=0o700)
            (cfg_dir / "sync_list").write_text("/Documents\n/Work\n", encoding="utf-8")

            _app, dialog = build_readonly_qualification_dialog(
                config_dir=cfg_dir,
                state_dir=state_dir,
                client_id="synthetic-c5a-client",
            )
            try:
                self.assertFalse(dialog.apply_button.isEnabled())
                self.assertIn("/Documents", dialog.preview_box.toPlainText())
                self.assertIn("/Work", dialog.preview_box.toPlainText())
                self.assertFalse((state_dir / "cloudthrum.lock").exists())
                self.assertFalse((state_dir / "tx-state.json").exists())
            finally:
                dialog.close()


if __name__ == "__main__":
    unittest.main()
