"""Synthetic provider adapters & policies for rclone v1.76.1 and abraunegg v2.5.12.

C5-F1 synthetic contracts only: never invokes real rclone or operational onedrive.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cloudthrum.core.discovery_contracts import (
    CONTRACT_VERSION,
    ContractValidationError,
    InventoryStatus,
    LazyFolderListing,
    ProviderFolderEntry,
    detect_name_collisions,
    parse_bounded_json,
)
from cloudthrum.core.identity_evidence import (
    AuthenticatedResourceBinding,
    EvidenceProvenance,
)

RCLONE_PINNED_VERSION = "v1.76.1"
RCLONE_PINNED_COMMIT = "90b51bb9bccc1df9ab0edb9524b30345315ab00b"
ABRAUNEGG_PINNED_VERSION = "v2.5.12"
ABRAUNEGG_PINNED_COMMIT = "abbb800775e61508fb6283dfd87cf81d8c2b1f37"

_MAX_RCLONE_PAYLOAD_BYTES = 4 * 1024 * 1024
_MAX_RCLONE_ITEMS = 2000
_ALLOWED_REQUESTED_SCOPES = frozenset({"files.read", "offline_access"})
_ALLOWED_EFFECTIVE_GRANTS = frozenset({"files.read", "offline_access", "user.read"})
_ALLOWED_LSJSON_KEYS = frozenset(
    {"Path", "Name", "Size", "MimeType", "ModTime", "IsDir", "ID", "Hashes"}
)


@dataclass(frozen=True)
class RcloneInvocationPolicy:
    """Least-privilege invocation and OAuth grant policy for optional rclone discovery."""

    approved_executable: str = "rclone"
    approved_remote: str = "cloudthrum_ro"
    protected_config_path: Path = Path("/etc/cloudthrum/rclone-ro.conf")
    disable_site_permission: bool = False
    requested_scopes: tuple[str, ...] = ("Files.Read", "offline_access")
    allow_client_credentials: bool = False
    allow_sharepoint_default_scope: bool = False
    allow_alternate_resource_token: bool = False
    allow_env_policy_override: bool = False


@dataclass(frozen=True)
class RcloneInvocationSpec:
    """Typed, validated inputs for constructing an exact read-only `rclone lsjson` argv."""

    executable: str
    remote_name: str
    parent_path: str
    config_path: Path
    env_overrides: dict[str, str] | None = None


def validate_rclone_scopes(
    policy: RcloneInvocationPolicy,
    effective_cached_scopes: tuple[str, ...] | None,
) -> None:
    """Independently validate both requested scopes and effective cached OAuth grants."""
    if policy.disable_site_permission:
        raise ContractValidationError("disable_site_permission must be False.")
    if (
        policy.allow_client_credentials
        or policy.allow_sharepoint_default_scope
        or policy.allow_alternate_resource_token
        or policy.allow_env_policy_override
    ):
        raise ContractValidationError("Forbidden OAuth flow or environment policy override.")

    req_lower = {s.strip().lower() for s in policy.requested_scopes if isinstance(s, str)}
    if req_lower != _ALLOWED_REQUESTED_SCOPES:
        raise ContractValidationError(
            "Requested scopes must match the exact reduced-scope policy (Files.Read, offline_access)."
        )

    if not effective_cached_scopes:
        raise ContractValidationError("Unknown or missing effective cached OAuth grants; refusing invocation.")
    eff_lower = {s.strip().lower() for s in effective_cached_scopes if isinstance(s, str) and s.strip()}
    if "files.read" not in eff_lower:
        raise ContractValidationError("Effective cached grants missing required Files.Read scope.")
    unexpected = eff_lower - _ALLOWED_EFFECTIVE_GRANTS
    if unexpected:
        raise ContractValidationError(f"Rejected unexpected or overly broad OAuth grants: {sorted(unexpected)}")


def build_rclone_lsjson_argv(
    policy: RcloneInvocationPolicy,
    spec: RcloneInvocationSpec,
    effective_cached_scopes: tuple[str, ...] | None,
) -> tuple[str, ...]:
    """Construct an exact, fixed `rclone lsjson` argument vector from validated typed inputs."""
    validate_rclone_scopes(policy, effective_cached_scopes)

    if spec.env_overrides:
        raise ContractValidationError("Environment-based policy overrides are forbidden.")
    if spec.executable != policy.approved_executable:
        raise ContractValidationError("Unapproved rclone executable identity.")
    if spec.remote_name != policy.approved_remote:
        raise ContractValidationError("Unapproved rclone remote profile.")
    if spec.config_path != policy.protected_config_path:
        raise ContractValidationError("Unapproved rclone configuration path.")

    parent = spec.parent_path
    if (
        not isinstance(parent, str)
        or not parent.startswith("/")
        or parent.startswith("-")
        or any(ch in parent for ch in ("\x00", "\n", "\r", ";", "|", "&", "`", "$"))
        or ".." in parent.split("/")
    ):
        raise ContractValidationError("Invalid or unsafe rclone parent path.")

    rel_parent = parent.lstrip("/")
    target = f"{policy.approved_remote}:{rel_parent}"
    return (
        policy.approved_executable,
        "lsjson",
        "--config",
        str(policy.protected_config_path),
        "--dirs-only",
        "--max-depth",
        "1",
        target,
    )


def parse_rclone_lsjson_payload(
    raw_bytes: bytes,
    parent_path: str,
    parent_id: str,
    configured_drive_id: str,
    request_generation: int,
    expected_generation: int,
    observed_at: datetime | None = None,
    cancel_event: threading.Event | None = None,
) -> LazyFolderListing:
    """Parse synthetic `rclone lsjson --dirs-only` output (v1.76.1) into LazyFolderListing.

    Does NOT promote caller-provided identifiers into authenticated evidence or invent
    `RemoteItem` fields absent from rclone's lsjson output.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise ContractValidationError("rclone discovery cancelled.")
    if isinstance(request_generation, bool) or request_generation != expected_generation:
        raise ContractValidationError("Stale rclone discovery response fenced.")
    if not isinstance(parent_path, str) or not parent_path.startswith("/"):
        raise ContractValidationError("Invalid parent_path for rclone listing.")

    items = parse_bounded_json(raw_bytes, max_bytes=_MAX_RCLONE_PAYLOAD_BYTES)
    if not isinstance(items, list) or len(items) > _MAX_RCLONE_ITEMS:
        raise ContractValidationError("rclone lsjson output must be a bounded JSON array.")

    ts = observed_at if observed_at is not None else datetime.now(timezone.utc)
    seen_ids: set[str] = set()
    entries: list[ProviderFolderEntry] = []
    for item in items:
        if cancel_event is not None and cancel_event.is_set():
            raise ContractValidationError("rclone discovery cancelled during parsing.")
        if not isinstance(item, dict):
            raise ContractValidationError("rclone lsjson entry must be a JSON object.")
        extra_keys = set(item.keys()) - _ALLOWED_LSJSON_KEYS
        if extra_keys:
            raise ContractValidationError("Unexpected fields in rclone lsjson entry.")
        is_dir = item.get("IsDir")
        if not isinstance(is_dir, bool):
            raise ContractValidationError("rclone lsjson entry missing strict boolean IsDir.")
        if not is_dir:
            continue

        name = item.get("Name")
        fid = item.get("ID")
        rel_path = item.get("Path")
        if (
            not isinstance(name, str)
            or not name
            or "/" in name
            or not isinstance(fid, str)
            or not fid
            or not isinstance(rel_path, str)
            or not rel_path
        ):
            raise ContractValidationError("rclone lsjson directory entry missing valid Name, Path, or ID.")
        if fid in seen_ids:
            raise ContractValidationError(f"Duplicate rclone folder ID: {fid}")
        seen_ids.add(fid)

        prefix = "" if parent_path == "/" else parent_path.rstrip("/")
        full_path = f"{prefix}/{name}"
        # rclone lsjson does not attest drive ownership or alias status; mark CACHED (unverified).
        entries.append(
            ProviderFolderEntry(
                parent_id=parent_id,
                owning_drive_id=configured_drive_id,
                folder_id=fid,
                name=name,
                path=full_path,
                child_count=None,
                is_shared_item=False,
                is_foreign_drive_alias=False,
                provenance=EvidenceProvenance.CACHED,
            )
        )

    if cancel_event is not None and cancel_event.is_set():
        raise ContractValidationError("rclone discovery cancelled before returning result.")

    entries_tuple = tuple(entries)
    return LazyFolderListing(
        contract_version=CONTRACT_VERSION,
        parent_id=parent_id,
        owning_drive_id=configured_drive_id,
        entries=entries_tuple,
        status=InventoryStatus.PARTIAL,
        request_generation=request_generation,
        observed_at=ts,
        continuation=None,
        provider_name=f"rclone:{RCLONE_PINNED_VERSION}",
        collisions=detect_name_collisions(entries_tuple),
        is_recursive_snapshot=False,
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
