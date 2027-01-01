"""Provider-neutral lazy folder-discovery contracts, validation, and evidence classifier."""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from urllib.parse import urlparse

from cloudthrum.core.discovery import DiscoverySnapshot
from cloudthrum.core.identity_evidence import (
    EvidenceProvenance,
    IdentityMatchResult,
)

CONTRACT_VERSION = "1.0"
_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
_MAX_ITEMS_PER_PAGE = 2000
_MAX_PAGES = 100
_CREDENTIAL_KEY_MARKERS = (
    "token",
    "secret",
    "password",
    "authorization",
    "cookie",
    "client_secret",
    "refresh_token",
    "access_token",
    "bearer",
)
_ALLOWED_LISTING_KEYS = frozenset(
    {
        "contract_version",
        "parent_id",
        "owning_drive_id",
        "entries",
        "status",
        "request_generation",
        "observed_at",
        "continuation",
        "provider_name",
    }
)
_ALLOWED_ENTRY_KEYS = frozenset(
    {
        "parent_id",
        "owning_drive_id",
        "folder_id",
        "name",
        "path",
        "child_count",
        "is_shared_item",
        "is_foreign_drive_alias",
        "provenance",
    }
)


class ContractValidationError(ValueError):
    """Raised when a provider-neutral discovery payload fails bounded validation."""


class InventoryStatus(Enum):
    """Explicit provider-neutral inventory coverage and lifecycle status."""

    NOT_LOADED = "not_loaded"
    LOADING = "loading"
    PARTIAL = "partial"
    TRAVERSAL_COMPLETE_FOR_PARENT = "traversal_complete_for_parent"
    VERIFIED_EMPTY = "verified_empty"
    STALE = "stale"
    UNAVAILABLE = "unavailable"
    MALFORMED = "malformed"
    CANCELLED = "cancelled"
    AUTHORITATIVELY_COMPLETE = "authoritatively_complete"


class EvidenceTier(Enum):
    """Theoretical sufficiency tiers (never enable operational Apply during C5-F1)."""

    PREVIEW_ONLY = "preview_only"
    APPLY_PARENT_RULE_ONLY = "apply_parent_rule_only"
    APPLY_AUTHORIZING = "apply_authorizing"


@dataclass(frozen=True)
class ProviderFolderEntry:
    """Normalized provider-neutral folder entry."""

    parent_id: str
    owning_drive_id: str
    folder_id: str
    name: str
    path: str
    child_count: int | None
    is_shared_item: bool
    is_foreign_drive_alias: bool
    provenance: EvidenceProvenance


@dataclass(frozen=True)
class LazyFolderListing:
    """Versioned, bounded lazy folder-listing result for a single parent."""

    contract_version: str
    parent_id: str
    owning_drive_id: str
    entries: tuple[ProviderFolderEntry, ...]
    status: InventoryStatus
    request_generation: int
    observed_at: datetime
    continuation: str | None
    provider_name: str
    collisions: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvidenceClassification:
    """Theoretical sufficiency classification with operational Apply permanently disabled."""

    tier: EvidenceTier
    reasons: tuple[str, ...]
    operational_apply_allowed: bool = False

    def __post_init__(self) -> None:
        if self.operational_apply_allowed:
            raise ValueError("Operational Apply cannot be enabled via EvidenceClassification.")


def _check_no_credential_keys(obj: dict) -> None:
    for k in obj.keys():
        low = str(k).lower()
        if any(marker in low for marker in _CREDENTIAL_KEY_MARKERS):
            # Never include the value in diagnostics.
            raise ContractValidationError(f"Rejected unexpected credential-bearing field: {k!r}")


def validate_continuation(
    continuation: str | None,
    seen_continuations: set[str],
    expected_host: str | None = None,
    page_index: int = 0,
) -> None:
    """Reject pagination cycles, page-limit overflow, and foreign-host continuations."""
    if page_index >= _MAX_PAGES:
        raise ContractValidationError("Exceeded maximum discovery page limit.")
    if continuation is None:
        return
    if continuation in seen_continuations:
        raise ContractValidationError("Pagination continuation cycle detected.")
    seen_continuations.add(continuation)
    if expected_host is not None and (
        continuation.startswith("http://") or continuation.startswith("https://")
    ):
        parsed = urlparse(continuation)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != expected_host.lower():
            raise ContractValidationError("Rejected foreign-host or non-HTTPS continuation URL.")


def detect_name_collisions(entries: tuple[ProviderFolderEntry, ...]) -> tuple[str, ...]:
    """Detect Unicode NFC/NFD or case-insensitive collisions within the same parent."""
    seen: dict[str, str] = {}
    collisions: list[str] = []
    for entry in entries:
        key = unicodedata.normalize("NFC", entry.name).casefold()
        if key in seen:
            collisions.append(f"Name collision between {seen[key]!r} and {entry.name!r}")
        else:
            seen[key] = entry.name
    return tuple(collisions)


def parse_validated_lazy_listing(
    raw_bytes: bytes,
    expected_generation: int,
    cancelled: bool = False,
    seen_continuations: set[str] | None = None,
    expected_continuation_host: str | None = None,
    page_index: int = 0,
) -> LazyFolderListing:
    """Parse and strictly validate a provider-neutral JSON listing payload."""
    if cancelled:
        raise ContractValidationError("Discovery request was cancelled.")
    if len(raw_bytes) > _MAX_PAYLOAD_BYTES:
        raise ContractValidationError("Discovery payload exceeds maximum allowed size.")
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractValidationError(f"Malformed discovery JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ContractValidationError("Discovery payload root must be a JSON object.")
    _check_no_credential_keys(data)
    extra_keys = set(data.keys()) - _ALLOWED_LISTING_KEYS
    if extra_keys:
        raise ContractValidationError(f"Unexpected discovery keys: {sorted(extra_keys)}")

    if data.get("contract_version") != CONTRACT_VERSION:
        raise ContractValidationError("Unsupported discovery contract_version.")
    gen = data.get("request_generation")
    if not isinstance(gen, int) or gen != expected_generation:
        raise ContractValidationError("Stale or mismatched request_generation.")

    parent_id = data.get("parent_id")
    owning_drive_id = data.get("owning_drive_id")
    provider_name = data.get("provider_name")
    if (
        not isinstance(parent_id, str)
        or not parent_id
        or not isinstance(owning_drive_id, str)
        or not owning_drive_id
        or not isinstance(provider_name, str)
        or not provider_name
    ):
        raise ContractValidationError("Missing required parent_id, owning_drive_id, or provider_name.")

    try:
        status = InventoryStatus(str(data.get("status")))
    except ValueError as exc:
        raise ContractValidationError("Invalid inventory status.") from exc

    try:
        observed_at = datetime.fromisoformat(str(data.get("observed_at")))
    except ValueError as exc:
        raise ContractValidationError("Invalid observed_at timestamp.") from exc
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ContractValidationError("observed_at must be timezone-aware.")

    continuation = data.get("continuation")
    if continuation is not None and not isinstance(continuation, str):
        raise ContractValidationError("continuation must be a string or null.")
    validate_continuation(
        continuation,
        seen_continuations if seen_continuations is not None else set(),
        expected_host=expected_continuation_host,
        page_index=page_index,
    )

    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list) or len(raw_entries) > _MAX_ITEMS_PER_PAGE:
        raise ContractValidationError("entries must be a bounded list.")

    seen_ids: set[str] = set()
    parsed_entries: list[ProviderFolderEntry] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            raise ContractValidationError("Each discovery entry must be an object.")
        _check_no_credential_keys(item)
        extra_item_keys = set(item.keys()) - _ALLOWED_ENTRY_KEYS
        if extra_item_keys:
            raise ContractValidationError(f"Unexpected entry keys: {sorted(extra_item_keys)}")

        fid = item.get("folder_id")
        pid = item.get("parent_id")
        did = item.get("owning_drive_id")
        name = item.get("name")
        path = item.get("path")
        if (
            not isinstance(fid, str)
            or not fid
            or not isinstance(pid, str)
            or not pid
            or not isinstance(did, str)
            or not did
            or not isinstance(name, str)
            or not name
            or not isinstance(path, str)
            or not path.startswith("/")
        ):
            raise ContractValidationError("Discovery entry missing required valid identifiers/path.")
        if fid in seen_ids:
            raise ContractValidationError(f"Duplicate folder_id in listing: {fid}")
        seen_ids.add(fid)

        if pid != parent_id:
            raise ContractValidationError("Entry parent_id does not match listing parent_id.")
        is_foreign = bool(item.get("is_foreign_drive_alias", False))
        if not is_foreign and did != owning_drive_id:
            raise ContractValidationError("Entry owning_drive_id does not match listing drive.")

        child_count = item.get("child_count")
        if child_count is not None and (not isinstance(child_count, int) or child_count < 0):
            raise ContractValidationError("child_count must be a non-negative integer or null.")

        try:
            prov = EvidenceProvenance(str(item.get("provenance", "authenticated")))
        except ValueError as exc:
            raise ContractValidationError("Invalid entry provenance.") from exc

        parsed_entries.append(
            ProviderFolderEntry(
                parent_id=pid,
                owning_drive_id=did,
                folder_id=fid,
                name=name,
                path=path,
                child_count=child_count,
                is_shared_item=bool(item.get("is_shared_item", False)),
                is_foreign_drive_alias=is_foreign,
                provenance=prov,
            )
        )

    entries_tuple = tuple(parsed_entries)
    collisions = detect_name_collisions(entries_tuple)
    return LazyFolderListing(
        contract_version=CONTRACT_VERSION,
        parent_id=parent_id,
        owning_drive_id=owning_drive_id,
        entries=entries_tuple,
        status=status,
        request_generation=gen,
        observed_at=observed_at,
        continuation=continuation,
        provider_name=provider_name,
        collisions=collisions,
    )


def classify_discovery_evidence(
    identity_match: IdentityMatchResult,
    listing: LazyFolderListing,
    selected_entry: ProviderFolderEntry | None = None,
    parent_rule_covers_descendants_acknowledged: bool = False,
    config_and_rule_digests_verified: bool = False,
    max_age_seconds: float = 300.0,
    now: datetime | None = None,
) -> EvidenceClassification:
    """Classify theoretical evidence sufficiency (operational Apply remains disabled)."""
    check_now = now if now is not None else datetime.now(timezone.utc)
    reasons: list[str] = []

    if not identity_match.resource_bound:
        reasons.append(f"Identity unbound: {identity_match.reason}")
    if not identity_match.policy_compliant:
        reasons.append(f"Policy not compliant: {identity_match.reason}")
    if listing.observed_at.tzinfo is None or (check_now - listing.observed_at).total_seconds() > max_age_seconds:
        reasons.append("Listing observation is stale.")
    if listing.collisions:
        reasons.append("Unresolved Unicode or case-folding name collisions present.")

    if reasons:
        return EvidenceClassification(
            tier=EvidenceTier.PREVIEW_ONLY,
            reasons=tuple(reasons),
            operational_apply_allowed=False,
        )

    if (
        listing.status == InventoryStatus.AUTHORITATIVELY_COMPLETE
        and config_and_rule_digests_verified
    ):
        return EvidenceClassification(
            tier=EvidenceTier.APPLY_AUTHORIZING,
            reasons=("Authoritative inventory, bound identity, policy, and digests verified (operational Apply disabled).",),
            operational_apply_allowed=False,
        )

    if (
        listing.status == InventoryStatus.TRAVERSAL_COMPLETE_FOR_PARENT
        and selected_entry is not None
        and not selected_entry.is_foreign_drive_alias
        and selected_entry.provenance == EvidenceProvenance.AUTHENTICATED
        and parent_rule_covers_descendants_acknowledged
    ):
        return EvidenceClassification(
            tier=EvidenceTier.APPLY_PARENT_RULE_ONLY,
            reasons=("Fresh parent evidence and bound identity verified; parent rule covers existing and future descendants (operational Apply disabled).",),
            operational_apply_allowed=False,
        )

    return EvidenceClassification(
        tier=EvidenceTier.PREVIEW_ONLY,
        reasons=(f"Listing status {listing.status.value!r} or selection acknowledgement is insufficient for Apply.",),
        operational_apply_allowed=False,
    )


def build_manual_fallback_listing(
    manual_paths: tuple[str, ...],
    existing_rules: tuple[str, ...],
    observed_at: datetime | None = None,
) -> LazyFolderListing:
    """Represent manually entered literal folder paths without remote verification."""
    ts = observed_at if observed_at is not None else datetime.now(timezone.utc)
    seen: set[str] = set()
    entries: list[ProviderFolderEntry] = []
    for raw in manual_paths:
        # Preserve exact spelling (never strip internal/meaningful spaces).
        if not raw.startswith("/") or raw == "/" or raw in seen:
            continue
        seen.add(raw)
        name = raw.rsplit("/", 1)[-1]
        entries.append(
            ProviderFolderEntry(
                parent_id="manual-root",
                owning_drive_id="unverified-manual",
                folder_id=f"manual:{raw}",
                name=name,
                path=raw,
                child_count=None,
                is_shared_item=False,
                is_foreign_drive_alias=False,
                provenance=EvidenceProvenance.CONFIGURED,
            )
        )
    # Preserve existing_rules visibility by ensuring no automatic scope expansion or clearing.
    _ = existing_rules
    return LazyFolderListing(
        contract_version=CONTRACT_VERSION,
        parent_id="manual-root",
        owning_drive_id="unverified-manual",
        entries=tuple(entries),
        status=InventoryStatus.UNAVAILABLE,
        request_generation=0,
        observed_at=ts,
        continuation=None,
        provider_name="manual",
        collisions=detect_name_collisions(tuple(entries)),
    )


def graph_snapshot_to_lazy_listing(
    snapshot: DiscoverySnapshot,
    request_generation: int = 1,
) -> LazyFolderListing:
    """Bounded compatibility adapter from C5-A DiscoverySnapshot to LazyFolderListing."""
    drive_id = snapshot.drive_id or "unknown-drive"
    prov = (
        EvidenceProvenance.AUTHENTICATED
        if snapshot.identity_verified and snapshot.source_kind == "remote_live"
        else EvidenceProvenance.CACHED
        if snapshot.source_kind == "cached"
        else EvidenceProvenance.AMBIGUOUS
    )
    entries = tuple(
        ProviderFolderEntry(
            parent_id=n.parent_path or "root",
            owning_drive_id=drive_id,
            folder_id=n.folder_id,
            name=n.name,
            path=n.path,
            child_count=n.child_count,
            is_shared_item=False,
            is_foreign_drive_alias=False,
            provenance=prov,
        )
        for n in snapshot.nodes
        if n.parent_path is None
    )
    status = (
        InventoryStatus.AUTHORITATIVELY_COMPLETE
        if snapshot.is_authoritative
        else InventoryStatus.VERIFIED_EMPTY
        if snapshot.is_complete and len(snapshot.nodes) == 0
        else InventoryStatus.PARTIAL
    )
    return LazyFolderListing(
        contract_version=CONTRACT_VERSION,
        parent_id="root",
        owning_drive_id=drive_id,
        entries=entries,
        status=status,
        request_generation=request_generation,
        observed_at=snapshot.fetched_at,
        continuation=None,
        provider_name="microsoft_graph",
        collisions=detect_name_collisions(entries),
    )
