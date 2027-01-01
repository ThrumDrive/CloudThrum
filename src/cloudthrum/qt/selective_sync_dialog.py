"""M2 graphical folder-selection and preview dialog (warm-neutral, preview-safe)."""

from __future__ import annotations

from PyQt6.QtCore import Qt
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

from cloudthrum.core.discovery import DiscoverySnapshot, RemoteFolderDiscoveryProvider
from cloudthrum.core.rule_planner import RulePlanResult, plan_sync_rules
from cloudthrum.core.selection import FolderSelectionModel, SelectionState


class SelectiveSyncDialog(QDialog):
    """Graphical folder-selection, review, and preview workflow for M2."""

    def __init__(
        self,
        discovery_provider: RemoteFolderDiscoveryProvider | None = None,
        current_rules: tuple[str, ...] = (),
        local_available_paths: tuple[str, ...] = (),
        operational_apply_enabled: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._provider = discovery_provider
        self._current_rules = current_rules
        self._operational_apply_enabled = operational_apply_enabled
        self._model = FolderSelectionModel(
            snapshot=None,
            current_sync_paths=set(current_rules),
            local_available_paths=set(local_available_paths),
        )
        self._items_by_path: dict[str, QTreeWidgetItem] = {}
        self._suppress_item_changed = False

        self.setWindowTitle("CloudThrum — Manage Synchronized Folders")
        self.setMinimumSize(520, 440)
        self.resize(720, 580)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(10)

        heading = QLabel("Manage Synchronized Folders")
        heading.setObjectName("heading")
        layout.addWidget(heading)

        self.source_label = QLabel(
            "Select folders to synchronize. Changes are previewed before any update."
        )
        self.source_label.setObjectName("subtitle")
        self.source_label.setWordWrap(True)
        layout.addWidget(self.source_label)

        top_bar = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Filter folders...")
        self.search_input.setAccessibleName("Filter folders")
        self.search_input.textChanged.connect(self._apply_filter)
        top_bar.addWidget(self.search_input, 1)

        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh_folders)
        top_bar.addWidget(self.refresh_button)

        self.discard_button = QPushButton("Discard changes")
        self.discard_button.clicked.connect(self.discard_changes)
        top_bar.addWidget(self.discard_button)
        layout.addLayout(top_bar)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Folder", "Sync status", "Local"])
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
            self._update_preview()

    def refresh_folders(self) -> None:
        """Fetch remote/fixture inventory and rebuild tree preserving pending choices."""
        if self._provider is None:
            return
        try:
            snapshot = self._provider.discover_folders()
        except Exception as exc:
            self.source_label.setText(f"Discovery unavailable: {exc}")
            return
        self.load_snapshot(snapshot)

    def load_snapshot(self, snapshot: DiscoverySnapshot) -> None:
        """Load a DiscoverySnapshot into the selection model and tree."""
        self._model.refresh_inventory(snapshot)
        source_desc = "Cached" if snapshot.source_kind == "cached" else "Current"
        self.source_label.setText(
            f"{source_desc} folder inventory ({len(snapshot.nodes)} folders)."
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
                else:
                    sync_text = (
                        "Pending add"
                        if state == SelectionState.SELECTED
                        else "Excluded"
                    )
                item.setText(1, sync_text)
                item.setText(
                    2, "Available" if self._model.is_locally_available(path) else "Cloud-only"
                )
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
        lines: list[str] = [
            f"Current scope: {', '.join(self._current_rules) or '(none)'}",
            f"Additions: {', '.join(plan.additions) or '(none)'}",
            f"Removals: {', '.join(plan.removals) or '(none)'}",
            f"Requires --resync: {'Yes' if plan.requires_resync else 'No'}",
        ]
        if plan.estimated_added_bytes is not None:
            lines.append(f"Estimated added size: {plan.estimated_added_bytes} bytes")
        for msg in plan.warnings:
            lines.append(f"Warning: {msg}")
        for msg in plan.errors:
            lines.append(f"Blocked: {msg}")
        for msg in plan.consequences:
            lines.append(f"Note: {msg}")
        if not self._operational_apply_enabled:
            lines.append(
                "Operational Apply is disabled in M2 preview mode until backend "
                "discovery and resync recovery are independently approved."
            )
        self.preview_box.setPlainText("\n".join(lines))
        self.apply_button.setEnabled(
            self._operational_apply_enabled and plan.ok and plan.requires_resync
        )
