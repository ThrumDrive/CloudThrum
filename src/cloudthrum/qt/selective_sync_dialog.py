"""M2 graphical folder-selection and preview dialog with async discovery."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from pathlib import Path

from PyQt6.QtCore import Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QDesktopServices
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cloudthrum.core.discovery import (
    DiscoveryCancelledError,
    DiscoverySnapshot,
    PaginatedGraphDiscoveryAdapter,
    RemoteFolderDiscoveryProvider,
    UrllibGraphTransport,
)
from cloudthrum.core.graph_auth import (
    AuthError,
    GraphAuthManager,
    PkceChallenge,
    PrivateTokenStore,
    VerifiedAccountIdentity,
    build_authorize_url,
    generate_pkce_challenge,
    resolve_graph_client_id,
)
from cloudthrum.core.oauth_callback import LoopbackOAuthListener
from cloudthrum.core.profile_identity import (
    IdentityTrustLevel,
    evaluate_profile_identity_status,
)
from cloudthrum.core.rule_planner import RulePlanResult, plan_sync_rules
from cloudthrum.core.selection import (
    FolderSelectionModel,
    LocalAvailability,
    SelectionState,
)


class WorkflowStage(Enum):
    """User-facing states for the M2 folder management workflow."""

    SYNC_ACCOUNT_CONNECTED = "OneDrive synchronization account connected"
    AUTH_REQUIRED = "Read-only folder discovery authorization required"
    AUTH_IN_PROGRESS = "Authorizing read-only folder discovery..."
    ACCOUNT_VERIFICATION = "Verifying Microsoft account and drive..."
    DISCOVERING = "Discovering remote folders..."
    SELECTION_READY = "Current synchronization selections"
    PENDING_CHANGES = "Pending folder changes"
    REVIEW_AND_CONFIRM = "Review and confirmation"
    BLOCKED = "Changes blocked"
    RECOVERY_REQUIRED = "Transaction recovery required"


def format_storage_bytes(num_bytes: int | None) -> str:
    """Format a byte count into human-readable storage units."""
    if num_bytes is None:
        return "Unknown"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


class SelectiveSyncDialog(QDialog):
    """Graphical folder-selection, async discovery, and preview workflow for M2."""

    _discovery_done = pyqtSignal(int, object, str)
    _discovery_progress = pyqtSignal(int, int)
    _auth_done = pyqtSignal(int, object, str)

    def __init__(
        self,
        discovery_provider: RemoteFolderDiscoveryProvider | None = None,
        current_rules: tuple[str, ...] = (),
        local_available_paths: tuple[str, ...] | None = None,
        operational_apply_enabled: bool = False,
        state_dir: Path | None = None,
        auth_manager: GraphAuthManager | None = None,
        client_id: str | None = None,
        url_opener: Callable[[str], bool] | None = None,
        listener_factory: Callable[[str], LoopbackOAuthListener] | None = None,
        transport_factory: Callable[[Callable[[], str]], UrllibGraphTransport] | None = None,
        backend_drive_id: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._provider = discovery_provider
        self._injected_provider = discovery_provider is not None
        self._current_rules = current_rules
        self._operational_apply_enabled = operational_apply_enabled
        self._state_dir = state_dir
        self._client_id = client_id or resolve_graph_client_id(state_dir)
        self._auth_manager = auth_manager
        if self._auth_manager is None and state_dir is not None and self._client_id:
            self._auth_manager = GraphAuthManager(
                client_id=self._client_id,
                token_store=PrivateTokenStore(state_dir),
            )
        self._url_opener = url_opener or (lambda url: QDesktopServices.openUrl(QUrl(url)))
        self._listener_factory = listener_factory or (
            lambda expected_state: LoopbackOAuthListener(
                expected_state=expected_state,
                port=0,
            )
        )
        self._transport_factory = transport_factory or (
            lambda token_fn: UrllibGraphTransport(access_token_provider=token_fn)
        )
        self._backend_drive_id = backend_drive_id
        self._model = FolderSelectionModel(
            snapshot=None,
            current_sync_paths=set(current_rules),
            local_available_paths=(
                set(local_available_paths) if local_available_paths is not None else None
            ),
        )
        self._items_by_path: dict[str, QTreeWidgetItem] = {}
        self._suppress_item_changed = False
        self._closed = False
        self._discovery_generation = 0
        self._auth_generation = 0
        self._cancel_event: threading.Event | None = None
        self._auth_cancel_event: threading.Event | None = None
        self._active_listener: LoopbackOAuthListener | None = None
        self._executor = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="cloudthrum-m2-discovery",
        )

        self._discovery_done.connect(self._handle_discovery_done)
        self._discovery_progress.connect(self._handle_discovery_progress)
        self._auth_done.connect(self._handle_auth_done)
        self._workflow_stage = (
            WorkflowStage.SYNC_ACCOUNT_CONNECTED
            if self._provider is not None
            else WorkflowStage.AUTH_REQUIRED
        )

        self.setWindowTitle("CloudThrum — Manage Synchronized Folders")
        self.setMinimumSize(520, 440)
        self.resize(740, 600)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)

        heading = QLabel("Manage Synchronized Folders")
        heading.setObjectName("heading")
        layout.addWidget(heading)

        self.stage_label = QLabel(self._workflow_stage.value)
        self.stage_label.setObjectName("status")
        self.stage_label.setWordWrap(True)
        layout.addWidget(self.stage_label)

        self.source_label = QLabel(
            "Separate read-only permission is used to list your remote folders; "
            "your OneDrive synchronization account remains connected."
        )
        self.source_label.setObjectName("subtitle")
        self.source_label.setWordWrap(True)
        layout.addWidget(self.source_label)

        auth_bar = QHBoxLayout()
        self.account_label = QLabel("Microsoft Graph discovery: Not connected")
        self.account_label.setWordWrap(True)
        auth_bar.addWidget(self.account_label, 1)

        self.connect_button = QPushButton("Connect Microsoft account")
        self.connect_button.clicked.connect(self.connect_microsoft_account)
        auth_bar.addWidget(self.connect_button)

        self.cancel_auth_button = QPushButton("Cancel sign-in")
        self.cancel_auth_button.setEnabled(False)
        self.cancel_auth_button.clicked.connect(self.cancel_authentication)
        auth_bar.addWidget(self.cancel_auth_button)

        self.disconnect_button = QPushButton("Disconnect")
        self.disconnect_button.setEnabled(False)
        self.disconnect_button.clicked.connect(self.disconnect_microsoft_account)
        auth_bar.addWidget(self.disconnect_button)
        layout.addLayout(auth_bar)

        top_bar = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Filter folders...")
        self.search_input.setAccessibleName("Filter folders")
        self.search_input.textChanged.connect(self._apply_filter)
        top_bar.addWidget(self.search_input, 1)

        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh_folders)
        top_bar.addWidget(self.refresh_button)

        self.cancel_discovery_button = QPushButton("Cancel")
        self.cancel_discovery_button.setEnabled(False)
        self.cancel_discovery_button.clicked.connect(self.cancel_discovery)
        top_bar.addWidget(self.cancel_discovery_button)

        self.discard_button = QPushButton("Discard changes")
        self.discard_button.clicked.connect(self.discard_changes)
        top_bar.addWidget(self.discard_button)
        layout.addLayout(top_bar)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Folder", "Sync status", "Local availability", "Size"])
        self.tree.setAccessibleName("Remote folder hierarchy")
        self.tree.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.tree, 2)

        preview_label = QLabel("Review & consequences preview")
        layout.addWidget(preview_label)

        self.preview_box = QPlainTextEdit()
        self.preview_box.setReadOnly(True)
        self.preview_box.setMinimumHeight(110)
        self.preview_box.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.preview_box, 1)

        footer_bar = QHBoxLayout()
        self.apply_button = QPushButton("Apply changes")
        self.apply_button.setEnabled(False)
        self.apply_button.setToolTip(
            "Operational configuration changes are disabled in M2 preview mode."
        )
        footer_bar.addWidget(self.apply_button)

        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close)
        footer_bar.addWidget(self.close_button)
        layout.addLayout(footer_bar)

        if self._provider is not None:
            self.refresh_folders()
        else:
            self._sync_auth_ui(None)
            self._update_preview()

    def _sync_auth_ui(self, identity: VerifiedAccountIdentity | None) -> None:
        if identity is None:
            self.account_label.setText(
                "Microsoft Graph discovery: Not connected (current sync rules remain inspectable)"
            )
            self.disconnect_button.setEnabled(False)
            self.refresh_button.setEnabled(self._provider is not None)
            return
        status = evaluate_profile_identity_status(
            graph_identity=identity,
            backend_drive_id=self._backend_drive_id,
            backend_trust=(
                IdentityTrustLevel.BACKEND_VERIFIED
                if self._backend_drive_id
                else IdentityTrustLevel.UNBOUND
            ),
        )
        who = identity.user_principal_name or identity.account_id
        self.account_label.setText(
            f"Connected: {who} | Drive: {identity.drive_id} | {status.summary}"
        )
        self.disconnect_button.setEnabled(True)
        self.refresh_button.setEnabled(True)

    def connect_microsoft_account(self) -> None:
        """Start interactive browser PKCE authorization with loopback callback."""
        if self._closed:
            return
        if self._auth_manager is None:
            client_id = self._client_id or resolve_graph_client_id(self._state_dir)
            if not client_id or self._state_dir is None:
                self.set_workflow_stage(WorkflowStage.AUTH_REQUIRED)
                self.source_label.setText(
                    "Set CLOUDTHRUM_GRAPH_CLIENT_ID (or graph-client-id.txt) with your "
                    "registered Microsoft Entra public-client ID to sign in."
                )
                return
            self._client_id = client_id
            self._auth_manager = GraphAuthManager(
                client_id=client_id,
                token_store=PrivateTokenStore(self._state_dir),
            )

        if self._auth_cancel_event is not None:
            self._auth_cancel_event.set()
        self._auth_generation += 1
        generation = self._auth_generation
        cancel_event = threading.Event()
        self._auth_cancel_event = cancel_event

        pkce_probe = generate_pkce_challenge(redirect_uri="http://127.0.0.1/callback")
        listener = self._listener_factory(pkce_probe.state)
        self._active_listener = listener
        try:
            listener.start()
            redirect_uri = listener.redirect_uri
        except Exception as exc:
            self._active_listener = None
            self._auth_cancel_event = None
            self.set_workflow_stage(WorkflowStage.AUTH_REQUIRED)
            self.source_label.setText(f"Unable to start loopback sign-in listener: {exc}")
            return

        pkce = PkceChallenge(
            code_verifier=pkce_probe.code_verifier,
            code_challenge=pkce_probe.code_challenge,
            state=pkce_probe.state,
            redirect_uri=redirect_uri,
        )
        client_id_val = self._client_id or self._auth_manager._client_id
        auth_url = build_authorize_url(client_id=client_id_val, pkce=pkce)
        self.set_workflow_stage(WorkflowStage.AUTH_IN_PROGRESS)
        self.source_label.setText(
            "Complete read-only sign-in in your browser. Your OneDrive sync account stays connected."
        )
        self.connect_button.setEnabled(False)
        self.cancel_auth_button.setEnabled(True)

        if not self._url_opener(auth_url):
            listener.stop()
            self._active_listener = None
            self._auth_cancel_event = None
            self.connect_button.setEnabled(True)
            self.cancel_auth_button.setEnabled(False)
            self.set_workflow_stage(WorkflowStage.AUTH_REQUIRED)
            self.source_label.setText("Could not open system browser for sign-in.")
            return

        auth_manager = self._auth_manager

        def _auth_worker() -> None:
            try:
                cb = listener.wait_for_callback(
                    timeout_seconds=180.0,
                    cancel_event=cancel_event,
                )
                if cb.error:
                    raise AuthError(f"Authorization denied or failed: {cb.error}")
                if not cb.code:
                    raise AuthError("Authorization callback did not include a code.")
                bundle = auth_manager.exchange_code_with_pkce(
                    code=cb.code,
                    pkce=pkce,
                    returned_state=cb.state or "",
                    cancel_event=cancel_event,
                )
                self._auth_done.emit(generation, bundle.identity, "")
            except Exception as exc:
                self._auth_done.emit(generation, None, str(exc))
            finally:
                listener.stop()

        self._executor.submit(_auth_worker)

    def cancel_authentication(self) -> None:
        """Cancel in-flight interactive OAuth authorization."""
        self._auth_generation += 1
        if self._auth_cancel_event is not None:
            self._auth_cancel_event.set()
            self._auth_cancel_event = None
        if self._active_listener is not None:
            self._active_listener.stop()
            self._active_listener = None
        self.connect_button.setEnabled(True)
        self.cancel_auth_button.setEnabled(False)
        self.set_workflow_stage(WorkflowStage.AUTH_REQUIRED)
        self.source_label.setText("Microsoft account sign-in cancelled.")

    def disconnect_microsoft_account(self) -> None:
        """Disconnect Graph discovery credentials without touching OneDrive sync config."""
        self.cancel_authentication()
        self.cancel_discovery()
        if self._auth_manager is not None:
            self._auth_manager.disconnect()
        if not self._injected_provider:
            self._provider = None
        self._model = FolderSelectionModel(
            snapshot=None,
            current_sync_paths=set(self._current_rules),
        )
        self._items_by_path.clear()
        self._suppress_item_changed = True
        try:
            self.tree.clear()
        finally:
            self._suppress_item_changed = False
        self._sync_auth_ui(None)
        self.set_workflow_stage(WorkflowStage.AUTH_REQUIRED)
        self.source_label.setText(
            "Disconnected read-only Graph discovery. Existing OneDrive sync rules are unchanged."
        )
        self._update_preview()

    def _handle_auth_done(
        self, generation: int, identity: VerifiedAccountIdentity | None, error: str
    ) -> None:
        if self._closed or generation != self._auth_generation:
            return
        self._auth_cancel_event = None
        self._active_listener = None
        self.connect_button.setEnabled(True)
        self.cancel_auth_button.setEnabled(False)
        if identity is None:
            if not self._injected_provider:
                self._provider = None
            self._model = FolderSelectionModel(
                snapshot=None,
                current_sync_paths=set(self._current_rules),
            )
            self._items_by_path.clear()
            self._suppress_item_changed = True
            try:
                self.tree.clear()
            finally:
                self._suppress_item_changed = False
            self._sync_auth_ui(None)
            self.set_workflow_stage(WorkflowStage.AUTH_REQUIRED)
            self.source_label.setText(error or "Microsoft account sign-in failed.")
            self._update_preview()
            return

        if not self._injected_provider and self._auth_manager is not None:
            auth_mgr = self._auth_manager
            transport = self._transport_factory(auth_mgr.get_access_token)
            self._provider = PaginatedGraphDiscoveryAdapter(
                page_fetcher=transport.fetch_page,
                verified_account_id=identity.account_id,
                verified_drive_id=identity.drive_id,
                identity_verified=True,
            )
        self._sync_auth_ui(identity)
        self.set_workflow_stage(WorkflowStage.ACCOUNT_VERIFICATION)
        self.refresh_folders()

    def set_workflow_stage(self, stage: WorkflowStage) -> None:
        """Update the user-facing workflow stage banner."""
        self._workflow_stage = stage
        self.stage_label.setText(stage.value)

    def refresh_folders(self) -> None:
        """Start asynchronous folder discovery with cancellation & late-result fencing."""
        if self._provider is None or self._closed:
            return
        if self._cancel_event is not None:
            self._cancel_event.set()

        self._discovery_generation += 1
        generation = self._discovery_generation
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self.refresh_button.setEnabled(False)
        self.cancel_discovery_button.setEnabled(True)
        self.set_workflow_stage(WorkflowStage.DISCOVERING)
        self.source_label.setText("Discovering remote folders...")

        provider = self._provider

        def _worker() -> None:
            try:
                snap = provider.discover_folders(
                    cancel_event=cancel_event,
                    on_progress=lambda count: self._discovery_progress.emit(
                        generation, count
                    ),
                )
                self._discovery_done.emit(generation, snap, "")
            except DiscoveryCancelledError:
                self._discovery_done.emit(generation, None, "Discovery cancelled.")
            except Exception as exc:
                self._discovery_done.emit(generation, None, f"Discovery failed: {exc}")

        self._executor.submit(_worker)

    def cancel_discovery(self) -> None:
        """Cancel in-flight folder discovery."""
        self._discovery_generation += 1
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._cancel_event = None
        self.refresh_button.setEnabled(True)
        self.cancel_discovery_button.setEnabled(False)
        self.source_label.setText("Folder discovery cancelled.")

    def _handle_discovery_progress(self, generation: int, count: int) -> None:
        if self._closed or generation != self._discovery_generation:
            return
        self.source_label.setText(f"Discovering remote folders ({count} found)...")

    def _handle_discovery_done(
        self, generation: int, snapshot: DiscoverySnapshot | None, error: str
    ) -> None:
        if self._closed or generation != self._discovery_generation:
            return
        self._cancel_event = None
        self.refresh_button.setEnabled(True)
        self.cancel_discovery_button.setEnabled(False)
        if snapshot is not None:
            self.load_snapshot(snapshot)
        else:
            self.source_label.setText(error or "Folder discovery unavailable.")

    def load_snapshot(self, snapshot: DiscoverySnapshot) -> None:
        """Load a DiscoverySnapshot into the selection model and tree."""
        self._model.refresh_inventory(snapshot)
        if snapshot.source_kind == "synthetic":
            provenance = "Synthetic preview only (not your actual OneDrive account)"
        elif snapshot.source_kind == "cached":
            provenance = "Cached folder inventory (refresh for live status)"
        else:
            provenance = "Live remote folder inventory"
        completeness = "" if snapshot.is_complete else " — INCOMPLETE"
        self.source_label.setText(
            f"{provenance}{completeness}: {len(snapshot.nodes)} folders."
        )
        self._rebuild_tree()
        self._update_preview()

    def discard_changes(self) -> None:
        """Revert pending selections to currently synchronized folders."""
        self._model.discard_changes()
        self._sync_tree_check_states()
        self._update_preview()

    def current_plan(self) -> RulePlanResult:
        """Compute the current RulePlanResult for review."""
        return plan_sync_rules(
            snapshot=self._model.snapshot,
            current_rules=self._current_rules,
            selected_paths=self._model.pending_selected_paths,
            blocked_exclusions=self._model.blocked_exclusions,
            local_available_paths=(
                {
                    n.path
                    for n in self._model.nodes()
                    if self._model.is_locally_available(n.path)
                }
                if self._model.snapshot is not None
                else None
            ),
            require_authoritative_inventory=self._operational_apply_enabled,
        )

    def _rebuild_tree(self) -> None:
        self._suppress_item_changed = True
        try:
            self.tree.clear()
            self._items_by_path.clear()
            for node in sorted(self._model.nodes(), key=lambda n: n.path):
                parent_item = self._items_by_path.get(node.parent_path)
                item = QTreeWidgetItem(
                    parent_item if parent_item is not None else self.tree
                )
                item.setText(0, node.name)
                item.setData(0, Qt.ItemDataRole.UserRole, node.path)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setText(3, format_storage_bytes(node.size_bytes))
                self._items_by_path[node.path] = item
            self.tree.expandAll()
            self._sync_tree_check_states()
        finally:
            self._suppress_item_changed = False

    def _sync_tree_check_states(self) -> None:
        self._suppress_item_changed = True
        try:
            for path, item in self._items_by_path.items():
                state = self._model.selection_state(path)
                if state == SelectionState.SELECTED:
                    item.setCheckState(0, Qt.CheckState.Checked)
                elif state == SelectionState.PARTIAL:
                    item.setCheckState(0, Qt.CheckState.PartiallyChecked)
                else:
                    item.setCheckState(0, Qt.CheckState.Unchecked)

                if self._model.is_currently_synchronized(path):
                    sync_text = (
                        "Synchronized"
                        if state != SelectionState.UNSELECTED
                        else "Pending removal"
                    )
                elif state == SelectionState.PARTIAL:
                    sync_text = "Partial (subfolders)"
                else:
                    sync_text = (
                        "Pending addition"
                        if state == SelectionState.SELECTED
                        else "Not synchronized"
                    )
                item.setText(1, sync_text)

                avail = self._model.local_availability(path)
                if avail == LocalAvailability.AVAILABLE:
                    avail_text = "On this device"
                elif avail == LocalAvailability.CLOUD_ONLY:
                    avail_text = "Online only"
                else:
                    avail_text = "Unknown"
                item.setText(2, avail_text)
        finally:
            self._suppress_item_changed = False

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._suppress_item_changed or column != 0:
            return
        path = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(path, str):
            return
        checked = item.checkState(0) == Qt.CheckState.Checked
        self._model.set_selected(path, checked)
        self._sync_tree_check_states()
        self._update_preview()

    def _apply_filter(self, query: str) -> None:
        visible = self._model.filter_visible_paths(query)
        for path, item in self._items_by_path.items():
            item.setHidden(path not in visible)

    def _update_preview(self) -> None:
        plan = self.current_plan()
        if not plan.ok:
            self.set_workflow_stage(WorkflowStage.BLOCKED)
        elif plan.additions or plan.removals:
            self.set_workflow_stage(WorkflowStage.PENDING_CHANGES)
        elif self._model.snapshot is not None:
            self.set_workflow_stage(WorkflowStage.SELECTION_READY)

        lines: list[str] = [
            f"Currently synchronized: {', '.join(self._current_rules) or '(none)'}",
            f"Pending additions: {', '.join(plan.additions) or '(none)'}",
            f"Pending removals: {', '.join(plan.removals) or '(none)'}",
            f"Index rebuild (resync) required: {'Yes' if plan.requires_resync else 'No'}",
        ]
        if plan.remote_folder_bytes is not None:
            lines.append(
                f"Remote folder size: {format_storage_bytes(plan.remote_folder_bytes)}"
            )
        if plan.estimated_additional_download_bytes is not None:
            lines.append(
                "Estimated additional download: "
                f"{format_storage_bytes(plan.estimated_additional_download_bytes)}"
            )
        for msg in plan.warnings:
            lines.append(f"Notice: {msg}")
        for msg in plan.errors:
            lines.append(f"Blocked: {msg}")
        for msg in plan.consequences:
            lines.append(f"Impact: {msg}")
        if not self._operational_apply_enabled:
            lines.append(
                "Applying changes is disabled in M2 preview mode until live "
                "account discovery and index-rebuild recovery are approved."
            )
        self.preview_box.setPlainText("\n".join(lines))
        self.apply_button.setEnabled(
            self._operational_apply_enabled and plan.ok and plan.requires_resync
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closed = True
        self._discovery_generation += 1
        self._auth_generation += 1
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._cancel_event = None
        if self._auth_cancel_event is not None:
            self._auth_cancel_event.set()
            self._auth_cancel_event = None
        if self._active_listener is not None:
            self._active_listener.stop()
            self._active_listener = None
        self._executor.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)
        super().closeEvent(event)
