"""Hierarchical folder selection model with safe partial-exclusion guards."""

from __future__ import annotations

from enum import Enum

from cloudthrum.core.discovery import (
    DiscoverySnapshot,
    RemoteFolderNode,
    normalize_remote_folder_path,
)


class SelectionState(Enum):
    """Visual/logical state of a folder in the selection tree."""

    UNSELECTED = "unselected"
    SELECTED = "selected"
    PARTIAL = "partial"


class LocalAvailability(Enum):
    """Known vs unknown local availability of a folder's contents."""

    UNKNOWN = "unknown"
    AVAILABLE = "available"
    CLOUD_ONLY = "cloud_only"


class FolderSelectionModel:
    """Manages hierarchical folder selections, pending diffs, filtering, and refresh."""

    def __init__(
        self,
        snapshot: DiscoverySnapshot | None = None,
        current_sync_paths: set[str] | frozenset[str] = (),
        local_available_paths: set[str] | frozenset[str] | None = None,
    ) -> None:
        self._snapshot = snapshot
        self._current_sync = {
            normalize_remote_folder_path(p) for p in current_sync_paths if p.strip()
        }
        self._pending_selected: set[str] = set(self._current_sync)
        self._local_available: set[str] | None = (
            {normalize_remote_folder_path(p) for p in local_available_paths if p.strip()}
            if local_available_paths is not None
            else None
        )
        self._nodes_by_path: dict[str, RemoteFolderNode] = {}
        self._children_by_parent: dict[str, list[RemoteFolderNode]] = {}
        self._blocked_exclusions: dict[str, str] = {}
        if snapshot is not None:
            self._index_snapshot(snapshot)

    @property
    def snapshot(self) -> DiscoverySnapshot | None:
        """Return the active DiscoverySnapshot, if any."""
        return self._snapshot

    @property
    def current_sync_paths(self) -> frozenset[str]:
        """Return paths currently configured for synchronization."""
        return frozenset(self._current_sync)

    @property
    def pending_selected_paths(self) -> frozenset[str]:
        """Return paths currently selected by the user (pending + retained)."""
        return frozenset(self._pending_selected)

    @property
    def blocked_exclusions(self) -> dict[str, str]:
        """Return child exclusions blocked because they cannot be safely represented."""
        return dict(self._blocked_exclusions)

    def unrepresented_current_rules(self) -> tuple[str, ...]:
        """Return existing rules not present in the current discovery snapshot."""
        if not self._nodes_by_path:
            return tuple(sorted(self._current_sync))
        return tuple(
            sorted(p for p in self._current_sync if p not in self._nodes_by_path)
        )

    def missing_pending_paths(self) -> tuple[str, ...]:
        """Return pending selections not found in the current discovery snapshot."""
        if not self._nodes_by_path:
            return ()
        return tuple(
            sorted(p for p in self._pending_selected if p not in self._nodes_by_path)
        )

    def local_availability(self, path: str) -> LocalAvailability:
        """Return AVAILABLE, CLOUD_ONLY, or UNKNOWN for `path`."""
        if self._local_available is None:
            return LocalAvailability.UNKNOWN
        norm = normalize_remote_folder_path(path)
        if norm in self._local_available:
            return LocalAvailability.AVAILABLE
        return LocalAvailability.CLOUD_ONLY

    def is_locally_available(self, path: str) -> bool:
        """Return True only when local availability is known to be AVAILABLE."""
        return self.local_availability(path) == LocalAvailability.AVAILABLE

    def is_implicitly_included(self, path: str) -> bool:
        """Return True if an ancestor of `path` is explicitly selected."""
        norm = normalize_remote_folder_path(path)
        parts = [p for p in norm.split("/") if p]
        for depth in range(1, len(parts)):
            ancestor = "/" + "/".join(parts[:depth])
            if ancestor in self._pending_selected:
                return True
        return False

    def is_currently_synchronized(self, path: str) -> bool:
        """Return True if the folder is in the active `sync_list`."""
        return normalize_remote_folder_path(path) in self._current_sync

    def nodes(self) -> tuple[RemoteFolderNode, ...]:
        """Return indexed folder nodes."""
        return tuple(self._nodes_by_path.values())

    def children_of(self, parent_path: str) -> list[RemoteFolderNode]:
        """Return direct child folders of `parent_path`."""
        norm = normalize_remote_folder_path(parent_path)
        return list(self._children_by_parent.get(norm, ()))

    def selection_state(self, path: str) -> SelectionState:
        """Return SELECTED, PARTIAL, or UNSELECTED for `path`."""
        norm = normalize_remote_folder_path(path)
        if norm in self._pending_selected or self.is_implicitly_included(norm):
            return SelectionState.SELECTED
        prefix = norm + "/"
        if any(sel.startswith(prefix) for sel in self._pending_selected):
            return SelectionState.PARTIAL
        return SelectionState.UNSELECTED

    def set_selected(self, path: str, selected: bool) -> None:
        """Toggle `path` safely, blocking unsafe partial-parent exclusions."""
        norm = normalize_remote_folder_path(path)
        if norm == "/":
            return

        descendants = self._descendant_paths(norm)
        if selected:
            self._blocked_exclusions.pop(norm, None)
            self._pending_selected.add(norm)
            self._pending_selected.difference_update(descendants)
            return

        if self.is_implicitly_included(norm):
            # Deselecting a child of an already-selected parent cannot be represented
            # safely via positive-only rules without omitting loose files in the parent.
            self._blocked_exclusions[norm] = (
                f"Cannot exclude '{norm}' while its parent folder remains selected "
                "without risking omission of files stored directly in the parent. "
                "Deselect the parent folder and select individual subfolders instead."
            )
            return

        self._blocked_exclusions.pop(norm, None)
        self._pending_selected.discard(norm)
        self._pending_selected.difference_update(descendants)

    def discard_changes(self) -> None:
        """Revert all unapplied selections back to `current_sync_paths`."""
        self._pending_selected = set(self._current_sync)
        self._blocked_exclusions.clear()

    def refresh_inventory(self, new_snapshot: DiscoverySnapshot) -> None:
        """Update inventory while preserving pending selections (even if missing/renamed).

        Never interprets an empty or incomplete snapshot as authorization to
        remove existing synchronization selections.
        """
        self._snapshot = new_snapshot
        self._index_snapshot(new_snapshot)

    def filter_visible_paths(self, query: str) -> set[str]:
        """Return paths matching `query` plus all of their ancestor paths."""
        needle = query.strip().lower()
        if not needle:
            return set(self._nodes_by_path.keys())

        visible: set[str] = set()
        for path, node in self._nodes_by_path.items():
            if needle in node.name.lower() or needle in path.lower():
                visible.add(path)
                cur = node.parent_path
                while cur and cur != "/":
                    visible.add(cur)
                    parent_node = self._nodes_by_path.get(cur)
                    cur = parent_node.parent_path if parent_node else "/"
        return visible

    def diff(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return `(additions, removals)` relative to `current_sync_paths`."""
        additions = tuple(sorted(self._pending_selected - self._current_sync))
        removals = tuple(sorted(self._current_sync - self._pending_selected))
        return additions, removals

    def _index_snapshot(self, snapshot: DiscoverySnapshot) -> None:
        self._nodes_by_path.clear()
        self._children_by_parent.clear()
        for node in snapshot.nodes:
            norm_path = normalize_remote_folder_path(node.path)
            norm_parent = normalize_remote_folder_path(node.parent_path)
            indexed = RemoteFolderNode(
                folder_id=node.folder_id,
                name=node.name,
                path=norm_path,
                parent_path=norm_parent,
                child_count=node.child_count,
                size_bytes=node.size_bytes,
                is_cached=node.is_cached,
            )
            self._nodes_by_path[norm_path] = indexed
            self._children_by_parent.setdefault(norm_parent, []).append(indexed)

    def _descendant_paths(self, parent_path: str) -> set[str]:
        prefix = parent_path + "/"
        return {p for p in self._nodes_by_path if p.startswith(prefix)}
