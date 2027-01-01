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


if __name__ == "__main__":
    unittest.main()
