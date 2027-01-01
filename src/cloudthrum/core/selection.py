"""Hierarchical folder selection model with parent-child consistency."""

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


class FolderSelectionModel:
    """Manages hierarchical folder selections, pending diffs, filtering, and refresh."""

    def __init__(
        self,
        snapshot: DiscoverySnapshot | None = None,
        current_sync_paths: set[str] | frozenset[str] = (),
        local_available_paths: set[str] | frozenset[str] = (),
    ) -> None:
        self._snapshot = snapshot
        self._current_sync = {
            normalize_remote_folder_path(p) for p in current_sync_paths if p.strip()
        }
        self._pending_selected: set[str] = set(self._current_sync)
        self._local_available = {
            normalize_remote_folder_path(p) for p in local_available_paths if p.strip()
        }
        self._nodes_by_path: dict[str, RemoteFolderNode] = {}
        self._children_by_parent: dict[str, list[RemoteFolderNode]] = {}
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

    def is_locally_available(self, path: str) -> bool:
        """Return True if the folder's contents are recorded as available locally."""
        return normalize_remote_folder_path(path) in self._local_available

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
        if norm in self._pending_selected:
            return SelectionState.SELECTED
        prefix = norm + "/"
        if any(sel.startswith(prefix) for sel in self._pending_selected):
            return SelectionState.PARTIAL
        return SelectionState.UNSELECTED

    def set_selected(self, path: str, selected: bool) -> None:
        """Toggle `path` and its descendants consistently."""
        norm = normalize_remote_folder_path(path)
        if norm == "/":
            return

        descendants = self._descendant_paths(norm)
        if selected:
            self._pending_selected.add(norm)
            self._pending_selected.update(descendants)
        else:
            self._pending_selected.discard(norm)
            self._pending_selected.difference_update(descendants)
            # If an ancestor was selected, break it down into sibling selections
            # so deselecting a single child does not silently drop siblings.
            self._split_selected_ancestors_excluding(norm)

    def discard_changes(self) -> None:
        """Revert all unapplied selections back to `current_sync_paths`."""
        self._pending_selected = set(self._current_sync)

    def refresh_inventory(self, new_snapshot: DiscoverySnapshot) -> None:
        """Update inventory while preserving valid pending selections.

        Never interprets an empty or incomplete snapshot as authorization to
        remove existing synchronization selections.
        """
        self._snapshot = new_snapshot
        self._index_snapshot(new_snapshot)

        if not new_snapshot.is_complete or not new_snapshot.nodes:
            # Preserve existing selections safely when inventory is empty/incomplete.
            return

        known_paths = set(self._nodes_by_path.keys())
        preserved = {
            p
            for p in self._pending_selected
            if p in known_paths or p in self._current_sync
        }
        self._pending_selected = preserved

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

    def _split_selected_ancestors_excluding(self, excluded_path: str) -> None:
        parts = [p for p in excluded_path.split("/") if p]
        for depth in range(1, len(parts)):
            ancestor = "/" + "/".join(parts[:depth])
            if ancestor in self._pending_selected:
                self._pending_selected.discard(ancestor)
                for child in self._children_by_parent.get(ancestor, ()):
                    if child.path != excluded_path and not excluded_path.startswith(
                        child.path + "/"
                    ):
                        self._pending_selected.add(child.path)
                        self._pending_selected.update(self._descendant_paths(child.path))
