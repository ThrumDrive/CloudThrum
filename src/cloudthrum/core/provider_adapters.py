"""Synthetic provider adapters & policies for rclone v1.76.1 and abraunegg v2.5.12.

C5-F1 synthetic contracts only: never invokes real rclone or operational onedrive.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import datetime, timezone

from cloudthrum.core.discovery_contracts import (
    CONTRACT_VERSION,
    ContractValidationError,
    InventoryStatus,
    LazyFolderListing,
    ProviderFolderEntry,
    detect_name_collisions,
)
from cloudthrum.core.identity_evidence import (
    AuthenticatedResourceBinding,
    EvidenceProvenance,
)

RCLONE_PINNED_VERSION = "v1.76.1"
RCLONE_PINNED_COMMIT = "90b51bb9bccc1df9ab0edb9524b30345315ab00b"
ABRAUNEGG_PINNED_VERSION = "v2.5.12"
ABRAUNEGG_PINNED_COMMIT = "abbb800775e61508fb6283dfd87cf81d8c2b1f37"

_FORBIDDEN_RCLONE_SUBCOMMANDS = frozenset(
    {"mount", "sync", "bisync", "copy", "move", "delete", "purge", "rc", "rcd", "config"}
)
_ALLOWED_RCLONE_FLAGS = frozenset(
    {"--dirs-only", "--fast-list", "--max-depth", "1", "--config"}
)
_BROAD_GRANT_MARKERS = ("readwrite", ".all", "sites.", "fullcontrol")


@dataclass(frozen=True)
class RcloneInvocationPolicy:
    """Least-privilege invocation and OAuth grant policy for optional rclone discovery."""

    executable: str = "rclone"
    remote_name: str = "cloudthrum_ro:"
    disable_site_permission: bool = False
    requested_scopes: tuple[str, ...] = ("Files.Read", "offline_access")
    allow_client_credentials: bool = False
    allow_sharepoint_default_scope: bool = False
    allow_alternate_resource_token: bool = False


def validate_rclone_policy_and_command(
    policy: RcloneInvocationPolicy,
    argv: tuple[str, ...],
    effective_cached_scopes: tuple[str, ...] | None,
) -> None:
    """Enforce OAuth least privilege and fixed read-only command allowlist."""
    if policy.disable_site_permission:
        raise ContractValidationError("disable_site_permission must be False.")
    if policy.allow_client_credentials or policy.allow_sharepoint_default_scope or policy.allow_alternate_resource_token:
        raise ContractValidationError("Forbidden OAuth flow or SharePoint .default token derivation.")
    for s in policy.requested_scopes:
        if "sites" in s.lower():
            raise ContractValidationError("Sites permissions must be omitted from rclone scopes.")

    if not effective_cached_scopes:
        raise ContractValidationError("Unknown or missing effective cached OAuth grants; refusing invocation.")
    lowered = {s.strip().lower() for s in effective_cached_scopes}
    for s in lowered:
        if any(bad in s for bad in _BROAD_GRANT_MARKERS):
            raise ContractValidationError(f"Rejected broad cached OAuth grant: {s!r}")
    if "files.read" not in lowered:
        raise ContractValidationError("Cached OAuth grant missing required Files.Read scope.")

    if len(argv) < 3 or argv[0] != policy.executable or argv[1] != "lsjson":
        raise ContractValidationError("Only fixed `rclone lsjson` read-only invocation is permitted.")
    for token in argv[2:]:
        if any(ch in token for ch in (";", "|", "&", "`", "$", "\n", "\r")):
            raise ContractValidationError("Shell metacharacters rejected in rclone arguments.")
        if token in _FORBIDDEN_RCLONE_SUBCOMMANDS or token.startswith("--rc"):
            raise ContractValidationError(f"Forbidden rclone command or flag: {token!r}")


def parse_rclone_lsjson_payload(
    raw_bytes: bytes,
    parent_path: str,
    parent_id: str,
    owning_drive_id: str,
    request_generation: int,
    expected_generation: int,
    observed_at: datetime | None = None,
    cancel_event: threading.Event | None = None,
) -> LazyFolderListing:
    """Parse synthetic `rclone lsjson --dirs-only` output (v1.76.1) into LazyFolderListing.

    Note: rclone lsjson omits principal/tenant identity, independent root attestation,
    and OneNote items; an empty list cannot distinguish an empty drive from hidden/omitted items.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise ContractValidationError("rclone discovery cancelled.")
    if request_generation != expected_generation:
        raise ContractValidationError("Stale rclone discovery response fenced.")
    try:
        items = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractValidationError(f"Malformed rclone lsjson output: {exc}") from exc
    if not isinstance(items, list):
        raise ContractValidationError("rclone lsjson output must be a JSON array.")

    ts = observed_at if observed_at is not None else datetime.now(timezone.utc)
    seen_ids: set[str] = set()
    entries: list[ProviderFolderEntry] = []
    for item in items:
        if not isinstance(item, dict):
            raise ContractValidationError("rclone lsjson entry must be a JSON object.")
        for k in item.keys():
            if any(m in str(k).lower() for m in ("token", "secret", "password", "auth")):
                raise ContractValidationError(f"Rejected credential-bearing field in rclone output: {k!r}")
        if not item.get("IsDir", False):
            continue
        name = item.get("Name")
        fid = item.get("ID")
        if not isinstance(name, str) or not name or not isinstance(fid, str) or not fid:
            raise ContractValidationError("rclone lsjson directory entry missing Name or ID.")
        if fid in seen_ids:
            raise ContractValidationError(f"Duplicate rclone folder ID: {fid}")
        seen_ids.add(fid)

        remote_item = item.get("RemoteItem")
        is_foreign = isinstance(remote_item, dict) and remote_item.get("driveId") not in (
            None,
            owning_drive_id,
        )
        prefix = "" if parent_path == "/" else parent_path.rstrip("/")
        full_path = f"{prefix}/{name}"
        entries.append(
            ProviderFolderEntry(
                parent_id=parent_id,
                owning_drive_id=(
                    str(remote_item["driveId"]) if is_foreign else owning_drive_id
                ),
                folder_id=fid,
                name=name,
                path=full_path,
                child_count=None,  # rclone lsjson does not supply childCount
                is_shared_item=is_foreign,
                is_foreign_drive_alias=is_foreign,
                provenance=EvidenceProvenance.CACHED
                if not items
                else EvidenceProvenance.AUTHENTICATED,
            )
        )

    entries_tuple = tuple(entries)
    # Empty rclone lsjson cannot be marked VERIFIED_EMPTY or AUTHORITATIVELY_COMPLETE.
    status = (
        InventoryStatus.PARTIAL
        if len(entries_tuple) == 0
        else InventoryStatus.TRAVERSAL_COMPLETE_FOR_PARENT
    )
    return LazyFolderListing(
        contract_version=CONTRACT_VERSION,
        parent_id=parent_id,
        owning_drive_id=owning_drive_id,
        entries=entries_tuple,
        status=status,
        request_generation=request_generation,
        observed_at=ts,
        continuation=None,
        provider_name=f"rclone:{RCLONE_PINNED_VERSION}",
        collisions=detect_name_collisions(entries_tuple),
    )


@dataclass(frozen=True)
class AbrauneggDiagnosticSnapshot:
    """Synthetic representation of nonsecret drive/root/type diagnostics in v2.5.12.

    Unsupported as an authenticated identity interface; provenance is CACHED/UNAVAILABLE.
    """

    drive_id: str | None
    root_item_id: str | None
    drive_type: str | None
    cloud_environment: str | None
    observed_at: datetime
    backend_version: str = ABRAUNEGG_PINNED_VERSION

    def to_resource_binding(self) -> AuthenticatedResourceBinding | None:
        """Return non-authenticated (CACHED) binding; never promoted to AUTHENTICATED."""
        if not (self.drive_id and self.root_item_id and self.drive_type and self.cloud_environment):
            return None
        return AuthenticatedResourceBinding(
            cloud_environment=self.cloud_environment,
            effective_drive_id=self.drive_id,
            effective_root_item_id=self.root_item_id,
            drive_type=self.drive_type,
            observed_at=self.observed_at,
            attesting_provider="abraunegg-diagnostic",
            attesting_version=self.backend_version,
            provenance=EvidenceProvenance.CACHED,
        )
