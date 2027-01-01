"""Hardened remote folder discovery contracts, HTTPS transport, and adapters."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from cloudthrum.core.logging_utils import sanitize_log_line

_TRUSTED_GRAPH_HOST = "graph.microsoft.com"
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class DiscoveryCancelledError(RuntimeError):
    """Raised when folder discovery is cancelled by the user or dialog close."""


class DiscoveryFailedError(RuntimeError):
    """Raised when remote folder discovery fails."""


@dataclass(frozen=True)
class RemoteFolderNode:
    """Metadata for a single remote OneDrive folder (exact name/id preserved)."""

    folder_id: str
    name: str
    path: str
    parent_path: str
    child_count: int
    size_bytes: int | None = None
    is_cached: bool = False


@dataclass(frozen=True)
class DiscoverySnapshot:
    """Point-in-time remote folder inventory, provenance, and verified binding."""

    nodes: tuple[RemoteFolderNode, ...]
    fetched_at: datetime
    source_kind: str  # "remote_live", "cached", or "synthetic"
    is_complete: bool = True
    account_id: str | None = None
    drive_id: str | None = None
    identity_verified: bool = False
    total_quota_bytes: int | None = None
    used_quota_bytes: int | None = None
    free_quota_bytes: int | None = None

    @property
    def is_authoritative(self) -> bool:
        """Return True only for complete, non-empty, identity-verified live inventories."""
        return (
            self.source_kind == "remote_live"
            and self.is_complete
            and self.identity_verified
            and bool(self.account_id)
            and bool(self.drive_id)
            and len(self.nodes) > 0
        )


class RemoteFolderDiscoveryProvider(Protocol):
    """Read-only interface for enumerating remote OneDrive folders without syncing."""

    def discover_folders(
        self,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> DiscoverySnapshot:
        """Enumerate remote folders without downloading contents or mutating state."""


def normalize_remote_folder_path(raw_path: str) -> str:
    """Normalize a OneDrive folder path to leading-`/` without stripping folder spaces."""
    if not raw_path:
        return "/"
    cleaned = raw_path if raw_path.startswith("/") else "/" + raw_path
    if len(cleaned) > 1 and cleaned.endswith("/"):
        cleaned = cleaned.rstrip("/")
    return cleaned


def validate_graph_url(url: str) -> str:
    """Validate that a Graph endpoint or `@odata.nextLink` targets trusted HTTPS only."""
    if not url or any(ch in ("\r", "\n", "\x00") for ch in url):
        raise DiscoveryFailedError("Invalid empty or control-char Graph URL.")

    if url.startswith("/"):
        if not url.startswith("/v1.0/") or ".." in url.split("/"):
            raise DiscoveryFailedError("Untrusted relative Graph endpoint path.")
        return url

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise DiscoveryFailedError("Untrusted non-HTTPS Graph pagination link.")
    if parsed.username is not None or parsed.password is not None:
        raise DiscoveryFailedError("Graph URL must not contain userinfo credentials.")
    if parsed.hostname != _TRUSTED_GRAPH_HOST or parsed.port is not None:
        raise DiscoveryFailedError("Graph pagination link points to an untrusted host.")
    if not parsed.path.startswith("/v1.0/") or ".." in parsed.path.split("/"):
        raise DiscoveryFailedError("Untrusted Graph API path.")
    return url


class _BlockUntrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses all HTTP redirects so Authorization headers can never be forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise DiscoveryFailedError("Redirects are blocked on authenticated Graph discovery.")


class UrllibGraphTransport:
    """Bounded read-only HTTPS transport with retry/rate-limit handling and no redirects."""

    def __init__(
        self,
        access_token_provider: Callable[[], str],
        timeout_seconds: float = 15.0,
        max_retries: int = 2,
        max_response_bytes: int = _MAX_RESPONSE_BYTES,
    ) -> None:
        self._token_provider = access_token_provider
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._max_response_bytes = max_response_bytes

    def fetch_page(
        self,
        url: str,
        cancel_event: threading.Event | None = None,
        deadline_monotonic: float | None = None,
    ) -> dict:
        full_url = f"https://{_TRUSTED_GRAPH_HOST}{url}" if url.startswith("/") else url
        validate_graph_url(full_url)
        opener = urllib.request.build_opener(_BlockUntrustedRedirectHandler())

        for attempt in range(self._max_retries + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise DiscoveryCancelledError("Remote folder discovery was cancelled.")
            if deadline_monotonic is not None:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    raise DiscoveryFailedError("Graph discovery exceeded overall deadline.")
                effective_timeout = min(self._timeout_seconds, remaining)
            else:
                effective_timeout = self._timeout_seconds

            token = self._token_provider()
            req = urllib.request.Request(
                full_url,
                headers={"Authorization": f"Bearer {token}"},
                method="GET",
            )
            try:
                with opener.open(req, timeout=effective_timeout) as resp:
                    raw = resp.read(self._max_response_bytes + 1)
                    if len(raw) > self._max_response_bytes:
                        raise DiscoveryFailedError("Graph discovery response exceeded size limit.")
                    parsed = json.loads(raw.decode("utf-8"))
                    if not isinstance(parsed, dict):
                        raise DiscoveryFailedError("Malformed JSON object in Graph page.")
                    return parsed
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 503) and attempt < self._max_retries:
                    retry_after = exc.headers.get("Retry-After", "1")
                    delay = min(5.0, float(retry_after)) if retry_after.isdigit() else 1.0
                    if deadline_monotonic is not None and time.monotonic() + delay > deadline_monotonic:
                        raise DiscoveryFailedError("Graph discovery exceeded overall deadline.")
                    if cancel_event is not None and cancel_event.wait(delay):
                        raise DiscoveryCancelledError("Remote folder discovery was cancelled.")
                    if cancel_event is None:
                        time.sleep(delay)
                    continue
                raise DiscoveryFailedError(
                    f"Graph API returned HTTP {exc.code}."
                ) from exc
            except DiscoveryFailedError:
                raise
            except Exception as exc:
                safe = sanitize_log_line(str(exc), max_chars=160)
                raise DiscoveryFailedError(f"Graph transport failure: {safe}") from exc

        raise DiscoveryFailedError("Graph discovery failed after bounded retries.")


class PaginatedGraphDiscoveryAdapter:
    """Walks Microsoft Graph `/me/drive` folder pages read-only via an injected fetcher."""

    def __init__(
        self,
        page_fetcher: Callable[[str], dict],
        root_endpoint: str = "/v1.0/me/drive/root/children?$select=id,name,folder,parentReference,size",
        max_pages: int = 1000,
        max_folders: int = 50_000,
        max_depth: int = 64,
        overall_deadline_seconds: float = 60.0,
        verified_account_id: str | None = None,
        verified_drive_id: str | None = None,
        identity_verified: bool = False,
    ) -> None:
        validate_graph_url(root_endpoint)
        self._page_fetcher = page_fetcher
        self._root_endpoint = root_endpoint
        self._max_pages = max_pages
        self._max_folders = max_folders
        self._max_depth = max_depth
        self._overall_deadline_seconds = overall_deadline_seconds
        self._account_id = verified_account_id
        self._drive_id = verified_drive_id
        self._identity_verified = identity_verified

    def discover_folders(
        self,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> DiscoverySnapshot:
        """Recursively enumerate folders across paginated Graph responses."""
        nodes: list[RemoteFolderNode] = []
        seen_ids: set[str] = set()
        seen_paths: set[str] = set()
        seen_urls: set[str] = set()
        queue: list[tuple[str, str, int]] = [(self._root_endpoint, "/", 0)]
        pages_fetched = 0
        deadline = time.monotonic() + self._overall_deadline_seconds

        while queue:
            if cancel_event is not None and cancel_event.is_set():
                raise DiscoveryCancelledError("Remote folder discovery was cancelled.")
            if time.monotonic() > deadline:
                raise DiscoveryFailedError("Remote folder discovery exceeded overall deadline.")

            endpoint, parent_path, depth = queue.pop(0)
            next_url: str | None = validate_graph_url(endpoint)

            while next_url is not None:
                if cancel_event is not None and cancel_event.is_set():
                    raise DiscoveryCancelledError("Remote folder discovery was cancelled.")
                if time.monotonic() > deadline:
                    raise DiscoveryFailedError("Remote folder discovery exceeded overall deadline.")
                if next_url in seen_urls:
                    raise DiscoveryFailedError("Pagination cycle detected in remote discovery.")
                seen_urls.add(next_url)

                if pages_fetched >= self._max_pages:
                    raise DiscoveryFailedError(
                        f"Remote discovery exceeded page limit ({self._max_pages})."
                    )

                try:
                    payload = self._page_fetcher(next_url)
                except DiscoveryCancelledError:
                    raise
                except Exception as exc:
                    safe_msg = sanitize_log_line(str(exc), max_chars=200)
                    raise DiscoveryFailedError(
                        f"Remote folder discovery failed: {safe_msg}"
                    ) from exc

                pages_fetched += 1
                if not isinstance(payload, dict):
                    raise DiscoveryFailedError("Malformed discovery response page.")

                items = payload.get("value")
                if not isinstance(items, list):
                    raise DiscoveryFailedError("Malformed 'value' list in discovery page.")

                for item in items:
                    if not isinstance(item, dict):
                        raise DiscoveryFailedError("Malformed non-object entry in discovery page.")
                    if "folder" not in item:
                        continue

                    name = item.get("name")
                    folder_id = item.get("id")
                    if not isinstance(name, str) or not isinstance(folder_id, str):
                        raise DiscoveryFailedError("Folder entry missing string id or name.")
                    if not name or not folder_id or name in (".", "..") or "/" in name or "\x00" in name:
                        raise DiscoveryFailedError("Invalid folder name or id in discovery response.")

                    folder_meta = item.get("folder")
                    if not isinstance(folder_meta, dict) or "childCount" not in folder_meta:
                        raise DiscoveryFailedError("Folder entry missing required 'childCount' metadata.")
                    raw_child_count = folder_meta["childCount"]
                    if not isinstance(raw_child_count, int) or raw_child_count < 0:
                        raise DiscoveryFailedError("Invalid folder childCount metadata.")

                    folder_path = (
                        f"/{name}" if parent_path == "/" else f"{parent_path}/{name}"
                    )
                    if folder_id in seen_ids or folder_path in seen_paths:
                        raise DiscoveryFailedError(
                            f"Duplicate folder identity or path encountered: {folder_path}"
                        )
                    seen_ids.add(folder_id)
                    seen_paths.add(folder_path)

                    if len(nodes) >= self._max_folders:
                        raise DiscoveryFailedError(
                            f"Remote discovery exceeded folder limit ({self._max_folders})."
                        )

                    size_val = item.get("size")
                    size_bytes = (
                        size_val
                        if isinstance(size_val, int) and size_val >= 0
                        else None
                    )

                    nodes.append(
                        RemoteFolderNode(
                            folder_id=folder_id,
                            name=name,
                            path=folder_path,
                            parent_path=parent_path,
                            child_count=raw_child_count,
                            size_bytes=size_bytes,
                            is_cached=False,
                        )
                    )

                    if raw_child_count > 0:
                        if depth + 1 > self._max_depth:
                            raise DiscoveryFailedError(
                                f"Remote discovery exceeded max depth ({self._max_depth})."
                            )
                        encoded_id = urllib.parse.quote(folder_id, safe="")
                        child_ep = (
                            f"/v1.0/me/drive/items/{encoded_id}/children"
                            "?$select=id,name,folder,parentReference,size"
                        )
                        queue.append((child_ep, folder_path, depth + 1))

                if on_progress is not None:
                    on_progress(len(nodes))

                raw_next = payload.get("@odata.nextLink")
                if raw_next is None:
                    next_url = None
                elif isinstance(raw_next, str) and raw_next:
                    next_url = validate_graph_url(raw_next)
                else:
                    raise DiscoveryFailedError("Malformed @odata.nextLink in discovery page.")

        return DiscoverySnapshot(
            nodes=tuple(nodes),
            fetched_at=datetime.now(timezone.utc),
            source_kind="remote_live",
            is_complete=True,
            account_id=self._account_id,
            drive_id=self._drive_id,
            identity_verified=self._identity_verified,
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
