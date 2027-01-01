"""Remote folder discovery contracts and paginated Graph/fixture adapters."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol


class DiscoveryCancelledError(RuntimeError):
    """Raised when folder discovery is cancelled by the user or window close."""


class DiscoveryFailedError(RuntimeError):
    """Raised when remote folder discovery fails."""


@dataclass(frozen=True)
class RemoteFolderNode:
    """Metadata for a single remote OneDrive folder."""

    folder_id: str
    name: str
    path: str
    parent_path: str
    child_count: int = 0
    size_bytes: int | None = None
    is_cached: bool = False


@dataclass(frozen=True)
class DiscoverySnapshot:
    """Point-in-time remote folder inventory and optional storage quota."""

    nodes: tuple[RemoteFolderNode, ...]
    fetched_at: datetime
    source_kind: str  # "remote_live", "cached", or "synthetic"
    is_complete: bool = True
    total_quota_bytes: int | None = None
    used_quota_bytes: int | None = None
    free_quota_bytes: int | None = None


class RemoteFolderDiscoveryProvider(Protocol):
    """Read-only interface for enumerating remote OneDrive folders without syncing."""

    def discover_folders(
        self,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> DiscoverySnapshot:
        """Enumerate remote folders without downloading contents or mutating state."""


def normalize_remote_folder_path(raw_path: str) -> str:
    """Normalize a OneDrive folder path to leading-`/` form without trailing `/`."""
    cleaned = raw_path.strip()
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if len(cleaned) > 1 and cleaned.endswith("/"):
        cleaned = cleaned.rstrip("/")
    return cleaned


class PaginatedGraphDiscoveryAdapter:
    """Walks Microsoft Graph `/me/drive` folder pages read-only via an injected fetcher.

    Note: `abraunegg/onedrive` v2.5.12 has no read-only remote folder-tree CLI
    command; this adapter defines the paginated Graph contract without bundling
    or invoking operational OAuth credentials in M2.
    """

    def __init__(
        self,
        page_fetcher: Callable[[str], dict],
        root_endpoint: str = "/v1.0/me/drive/root/children?$select=id,name,folder,parentReference,size",
        max_pages: int = 1000,
    ) -> None:
        self._page_fetcher = page_fetcher
        self._root_endpoint = root_endpoint
        self._max_pages = max_pages

    def discover_folders(
        self,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> DiscoverySnapshot:
        """Recursively enumerate folders across paginated Graph responses."""
        nodes: list[RemoteFolderNode] = []
        queue: list[tuple[str, str]] = [(self._root_endpoint, "/")]
        pages_fetched = 0

        while queue:
            if cancel_event is not None and cancel_event.is_set():
                raise DiscoveryCancelledError("Remote folder discovery was cancelled.")

            endpoint, parent_path = queue.pop(0)
            next_url: str | None = endpoint

            while next_url is not None:
                if cancel_event is not None and cancel_event.is_set():
                    raise DiscoveryCancelledError("Remote folder discovery was cancelled.")
                if pages_fetched >= self._max_pages:
                    raise DiscoveryFailedError(
                        f"Remote discovery exceeded page limit ({self._max_pages})."
                    )

                try:
                    payload = self._page_fetcher(next_url)
                except DiscoveryCancelledError:
                    raise
                except Exception as exc:
                    raise DiscoveryFailedError(
                        f"Remote folder discovery failed: {exc}"
                    ) from exc

                pages_fetched += 1
                if not isinstance(payload, dict):
                    raise DiscoveryFailedError("Malformed discovery response page.")

                items = payload.get("value", [])
                if not isinstance(items, list):
                    raise DiscoveryFailedError("Malformed 'value' list in discovery page.")

                for item in items:
                    if not isinstance(item, dict) or "folder" not in item:
                        continue
                    name = str(item.get("name", "")).strip()
                    folder_id = str(item.get("id", "")).strip()
                    if not name or not folder_id:
                        continue
                    folder_path = (
                        f"/{name}" if parent_path == "/" else f"{parent_path}/{name}"
                    )
                    folder_meta = item.get("folder") or {}
                    child_count = int(folder_meta.get("childCount", 0) or 0)
                    size_val = item.get("size")
                    size_bytes = int(size_val) if isinstance(size_val, int) else None

                    nodes.append(
                        RemoteFolderNode(
                            folder_id=folder_id,
                            name=name,
                            path=folder_path,
                            parent_path=parent_path,
                            child_count=child_count,
                            size_bytes=size_bytes,
                            is_cached=False,
                        )
                    )
                    if child_count > 0:
                        child_ep = (
                            f"/v1.0/me/drive/items/{folder_id}/children"
                            "?$select=id,name,folder,parentReference,size"
                        )
                        queue.append((child_ep, folder_path))

                if on_progress is not None:
                    on_progress(len(nodes))

                raw_next = payload.get("@odata.nextLink")
                next_url = str(raw_next) if isinstance(raw_next, str) and raw_next else None

        return DiscoverySnapshot(
            nodes=tuple(nodes),
            fetched_at=datetime.now(timezone.utc),
            source_kind="remote_live",
            is_complete=True,
        )


class FixtureDiscoveryProvider:
    """Deterministic synthetic folder discovery provider for tests and preview."""

    def __init__(self, snapshot: DiscoverySnapshot) -> None:
        self._snapshot = snapshot

    def discover_folders(
        self,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> DiscoverySnapshot:
        if cancel_event is not None and cancel_event.is_set():
            raise DiscoveryCancelledError("Synthetic discovery cancelled.")
        if on_progress is not None:
            on_progress(len(self._snapshot.nodes))
        return self._snapshot
