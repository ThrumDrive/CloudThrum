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
from cloudthrum.core.rule_planner import validate_m2_folder_rule_path

CONTRACT_VERSION = "1.0"
_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
_MAX_AGGREGATE_BYTES = 32 * 1024 * 1024
_MAX_ITEMS_PER_PAGE = 2000
_MAX_PAGES = 100
_MAX_JSON_DEPTH = 12
_MAX_STRING_LEN = 4096
_CREDENTIAL_KEY_MARKERS = (
    "token",
    "secret",
    "password",
    "authorization",
    "cookie",
    "bearer",
    "credential",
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
    is_recursive_snapshot: bool = False


@dataclass(frozen=True)
class EvidenceClassification:
    """Theoretical sufficiency classification with operational Apply permanently disabled."""

    tier: EvidenceTier
    reasons: tuple[str, ...]
    operational_apply_allowed: bool = False

    def __post_init__(self) -> None:
        if self.operational_apply_allowed:
            raise ValueError("Operational Apply cannot be enabled via EvidenceClassification.")


@dataclass(frozen=True)
class ManualFallbackPreview:
    """Explicit unverified preview model for manually entered literal folder rules."""

    existing_rules: tuple[str, ...]
    proposed_additions: tuple[str, ...]
    proposed_removals: tuple[str, ...]
    duplicates: tuple[str, ...]
    overlapping_pairs: tuple[tuple[str, str], ...]
    invalid_paths: tuple[tuple[str, str], ...]
    unverified_paths: tuple[str, ...]
    listing: LazyFolderListing


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for k, v in pairs:
        if k in obj:
            raise ContractValidationError("Duplicate JSON key rejected.")
        low = str(k).lower()
        if any(marker in low for marker in _CREDENTIAL_KEY_MARKERS):
            raise ContractValidationError("Rejected unexpected credential-bearing field.")
        obj[k] = v
    return obj


def _check_depth_and_strings(node: object, depth: int = 0) -> None:
    if depth > _MAX_JSON_DEPTH:
        raise ContractValidationError("Discovery payload exceeds maximum JSON nesting depth.")
    if isinstance(node, dict):
        for v in node.values():
            _check_depth_and_strings(v, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _check_depth_and_strings(item, depth + 1)
    elif isinstance(node, str) and len(node) > _MAX_STRING_LEN:
        raise ContractValidationError("Discovery string field exceeds maximum length.")


def parse_bounded_json(raw_bytes: bytes, max_bytes: int = _MAX_PAYLOAD_BYTES) -> object:
    """Decode bounded UTF-8 JSON rejecting duplicate keys, credential fields, and excessive depth."""
    if len(raw_bytes) > max_bytes:
        raise ContractValidationError("Discovery payload exceeds maximum allowed size.")
    try:
        data = json.loads(
            raw_bytes.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except ContractValidationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractValidationError(f"Malformed discovery JSON: {exc}") from exc
    _check_depth_and_strings(data)
    return data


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
    if not continuation.strip():
        raise ContractValidationError("Continuation token cannot be blank.")
    if continuation in seen_continuations:
        raise ContractValidationError("Pagination continuation cycle detected.")
    seen_continuations.add(continuation)
    if expected_host is not None or continuation.startswith(("http://", "https://")):
        parsed = urlparse(continuation)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ContractValidationError("Continuation URL must use HTTPS.")
        if expected_host is not None and (parsed.hostname or "").lower() != expected_host.lower():
            raise ContractValidationError("Rejected foreign-host continuation URL.")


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


def _require_strict_bool(obj: dict[str, object], key: str, default: bool = False) -> bool:
    if key not in obj:
        return default
    val = obj[key]
    if not isinstance(val, bool):
        raise ContractValidationError(f"Field {key!r} must be a strict boolean.")
    return val


def parse_validated_lazy_listing(
    raw_bytes: bytes,
    expected_generation: int,
    cancelled: bool = False,
    seen_continuations: set[str] | None = None,
    seen_folder_ids: set[str] | None = None,
    seen_name_keys: dict[str, str] | None = None,
    expected_continuation_host: str | None = None,
    expected_parent_id: str | None = None,
    expected_drive_id: str | None = None,
    expected_provider_name: str | None = None,
    page_index: int = 0,
    aggregate_bytes_so_far: int = 0,
) -> LazyFolderListing:
    """Parse and strictly validate a provider-neutral JSON listing payload."""
    if cancelled:
        raise ContractValidationError("Discovery request was cancelled.")
    if aggregate_bytes_so_far + len(raw_bytes) > _MAX_AGGREGATE_BYTES:
        raise ContractValidationError("Aggregate discovery traversal exceeds size limit.")

    data = parse_bounded_json(raw_bytes, max_bytes=_MAX_PAYLOAD_BYTES)
    if not isinstance(data, dict):
        raise ContractValidationError("Discovery payload root must be a JSON object.")
    extra_keys = set(data.keys()) - _ALLOWED_LISTING_KEYS
    if extra_keys:
        raise ContractValidationError("Unexpected discovery root keys.")

    if data.get("contract_version") != CONTRACT_VERSION:
        raise ContractValidationError("Unsupported discovery contract_version.")
    gen = data.get("request_generation")
    if isinstance(gen, bool) or not isinstance(gen, int) or gen != expected_generation:
        raise ContractValidationError("Stale or invalid request_generation.")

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

    if expected_parent_id is not None and parent_id != expected_parent_id:
        raise ContractValidationError("Cross-page parent_id mismatch.")
    if expected_drive_id is not None and owning_drive_id != expected_drive_id:
        raise ContractValidationError("Cross-page owning_drive_id mismatch.")
    if expected_provider_name is not None and provider_name != expected_provider_name:
        raise ContractValidationError("Cross-page provider_name mismatch.")

    try:
        status = InventoryStatus(str(data.get("status")))
    except ValueError as exc:
        raise ContractValidationError("Invalid inventory status.") from exc

    obs_raw = data.get("observed_at")
    if not isinstance(obs_raw, str):
        raise ContractValidationError("observed_at must be an ISO-8601 string.")
    try:
        observed_at = datetime.fromisoformat(obs_raw)
    except ValueError as exc:
        raise ContractValidationError("Invalid observed_at timestamp.") from exc
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ContractValidationError("observed_at must be timezone-aware.")

    continuation = data.get("continuation")
    if continuation is not None and not isinstance(continuation, str):
        raise ContractValidationError("continuation must be a string or null.")
    if continuation is not None and status in (
        InventoryStatus.AUTHORITATIVELY_COMPLETE,
        InventoryStatus.TRAVERSAL_COMPLETE_FOR_PARENT,
        InventoryStatus.VERIFIED_EMPTY,
    ):
        raise ContractValidationError("Contradictory complete status with unresolved continuation.")

    validate_continuation(
        continuation,
        seen_continuations if seen_continuations is not None else set(),
        expected_host=expected_continuation_host,
        page_index=page_index,
    )

    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list) or len(raw_entries) > _MAX_ITEMS_PER_PAGE:
        raise ContractValidationError("entries must be a bounded list.")

    page_seen_ids = seen_folder_ids if seen_folder_ids is not None else set()
    page_name_keys = seen_name_keys if seen_name_keys is not None else {}
    collisions: list[str] = []
    parsed_entries: list[ProviderFolderEntry] = []

    for item in raw_entries:
        if not isinstance(item, dict):
            raise ContractValidationError("Each discovery entry must be an object.")
        extra_item_keys = set(item.keys()) - _ALLOWED_ENTRY_KEYS
        if extra_item_keys:
            raise ContractValidationError("Unexpected discovery entry keys.")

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
        if fid in page_seen_ids:
            raise ContractValidationError(f"Duplicate folder_id in listing: {fid}")
        page_seen_ids.add(fid)

        if pid != parent_id:
            raise ContractValidationError("Entry parent_id does not match listing parent_id.")
        is_foreign = _require_strict_bool(item, "is_foreign_drive_alias", default=False)
        is_shared = _require_strict_bool(item, "is_shared_item", default=False)
        if not is_foreign and did != owning_drive_id:
            raise ContractValidationError("Entry owning_drive_id does not match listing drive.")

        child_count = item.get("child_count")
        if child_count is not None and (
            isinstance(child_count, bool) or not isinstance(child_count, int) or child_count < 0
        ):
            raise ContractValidationError("child_count must be a non-negative integer or null.")

        if "provenance" not in item or not isinstance(item["provenance"], str):
            raise ContractValidationError("Discovery entry missing explicit provenance.")
        try:
            prov = EvidenceProvenance(item["provenance"])
        except ValueError as exc:
            raise ContractValidationError("Invalid entry provenance.") from exc

        name_key = unicodedata.normalize("NFC", name).casefold()
        if name_key in page_name_keys:
            collisions.append(f"Name collision between {page_name_keys[name_key]!r} and {name!r}")
        else:
            page_name_keys[name_key] = name

        parsed_entries.append(
            ProviderFolderEntry(
                parent_id=pid,
                owning_drive_id=did,
                folder_id=fid,
                name=name,
                path=path,
                child_count=child_count,
                is_shared_item=is_shared,
                is_foreign_drive_alias=is_foreign,
                provenance=prov,
            )
        )

    return LazyFolderListing(
        contract_version=CONTRACT_VERSION,
        parent_id=parent_id,
        owning_drive_id=owning_drive_id,
        entries=tuple(parsed_entries),
        status=status,
        request_generation=gen,
        observed_at=observed_at,
        continuation=continuation,
        provider_name=provider_name,
        collisions=tuple(collisions),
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

    if not identity_match.resource_bound or identity_match.context is None:
        reasons.append(f"Identity unbound or missing context: {identity_match.reason}")
    if not identity_match.policy_compliant:
        reasons.append(f"Policy not compliant: {identity_match.reason}")
    if listing.observed_at.tzinfo is None or listing.observed_at.utcoffset() is None:
        reasons.append("Listing observation lacks timezone.")
    else:
        age = (check_now - listing.observed_at).total_seconds()
        if age < 0 or age > max_age_seconds:
            reasons.append("Listing observation is stale or future-dated.")

    if identity_match.context is not None:
        ctx = identity_match.context
        if listing.owning_drive_id != ctx.effective_drive_id:
            reasons.append("Listing owning_drive_id does not match verified resource drive.")
        if listing.request_generation != ctx.request_generation:
            reasons.append("Listing request_generation does not match verified request.")
        if listing.provider_name != ctx.discovery_attester:
            reasons.append("Listing provider_name does not match verified discovery attester.")

    if listing.continuation is not None:
        reasons.append("Listing has unresolved pagination continuation.")
    if listing.status in (
        InventoryStatus.NOT_LOADED,
        InventoryStatus.LOADING,
        InventoryStatus.PARTIAL,
        InventoryStatus.STALE,
        InventoryStatus.UNAVAILABLE,
        InventoryStatus.MALFORMED,
        InventoryStatus.CANCELLED,
    ):
        reasons.append(f"Listing status {listing.status.value!r} is non-authoritative.")
    if listing.collisions:
        reasons.append("Unresolved Unicode or case-folding name collisions present.")
    if any(e.is_shared_item or e.is_foreign_drive_alias for e in listing.entries):
        reasons.append("Unresolved shared-item or foreign-drive aliases in listing.")

    if reasons:
        return EvidenceClassification(
            tier=EvidenceTier.PREVIEW_ONLY,
            reasons=tuple(reasons),
            operational_apply_allowed=False,
        )

    assert identity_match.context is not None
    ctx = identity_match.context

    if (
        listing.status == InventoryStatus.AUTHORITATIVELY_COMPLETE
        and listing.is_recursive_snapshot
        and len(listing.entries) > 0
        and config_and_rule_digests_verified
        and all(
            e.provenance == EvidenceProvenance.AUTHENTICATED
            and e.owning_drive_id == ctx.effective_drive_id
            for e in listing.entries
        )
    ):
        return EvidenceClassification(
            tier=EvidenceTier.APPLY_AUTHORIZING,
            reasons=("Authoritative recursive inventory, bound identity, policy, and digests verified (operational Apply disabled).",),
            operational_apply_allowed=False,
        )

    if (
        listing.status == InventoryStatus.TRAVERSAL_COMPLETE_FOR_PARENT
        and selected_entry is not None
        and selected_entry in listing.entries
        and selected_entry.parent_id == listing.parent_id
        and selected_entry.owning_drive_id == ctx.effective_drive_id
        and not selected_entry.is_shared_item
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
        reasons=(f"Listing status {listing.status.value!r} or selection checks are insufficient for Apply.",),
        operational_apply_allowed=False,
    )


def build_manual_fallback_listing(
    manual_paths: tuple[str, ...],
    existing_rules: tuple[str, ...],
    proposed_removals: tuple[str, ...] = (),
    observed_at: datetime | None = None,
) -> ManualFallbackPreview:
    """Represent manually entered literal folder paths while preserving existing rules."""
    ts = observed_at if observed_at is not None else datetime.now(timezone.utc)
    preserved_existing = tuple(existing_rules)
    existing_set = set(preserved_existing)
    removal_set = set(proposed_removals)

    seen_valid: set[str] = set()
    duplicates: list[str] = []
    invalid_paths: list[tuple[str, str]] = []
    valid_paths: list[str] = []
    entries: list[ProviderFolderEntry] = []

    for raw in manual_paths:
        norm, err = validate_m2_folder_rule_path(raw)
        if norm is None:
            invalid_paths.append((raw, err or "Invalid literal path."))
            continue
        if raw in seen_valid:
            duplicates.append(raw)
            continue
        seen_valid.add(raw)
        valid_paths.append(raw)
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

    for ex in preserved_existing:
        if ex not in removal_set and ex not in seen_valid:
            norm_ex, _ = validate_m2_folder_rule_path(ex)
            if norm_ex is not None:
                entries.append(
                    ProviderFolderEntry(
                        parent_id="manual-root",
                        owning_drive_id="unverified-manual",
                        folder_id=f"manual:{ex}",
                        name=ex.rsplit("/", 1)[-1],
                        path=ex,
                        child_count=None,
                        is_shared_item=False,
                        is_foreign_drive_alias=False,
                        provenance=EvidenceProvenance.CONFIGURED,
                    )
                )

    all_active = sorted({*valid_paths, *(existing_set - removal_set)})
    overlaps: list[tuple[str, str]] = []
    for i, p1 in enumerate(all_active):
        for p2 in all_active[i + 1 :]:
            if p2.startswith(p1.rstrip("/") + "/"):
                overlaps.append((p1, p2))

    proposed_additions = tuple(p for p in valid_paths if p not in existing_set)
    actual_removals = tuple(r for r in proposed_removals if r in existing_set)
    entries_tuple = tuple(entries)
    listing = LazyFolderListing(
        contract_version=CONTRACT_VERSION,
        parent_id="manual-root",
        owning_drive_id="unverified-manual",
        entries=entries_tuple,
        status=InventoryStatus.UNAVAILABLE,
        request_generation=0,
        observed_at=ts,
        continuation=None,
        provider_name="manual",
        collisions=detect_name_collisions(entries_tuple),
        is_recursive_snapshot=False,
    )
    return ManualFallbackPreview(
        existing_rules=preserved_existing,
        proposed_additions=proposed_additions,
        proposed_removals=actual_removals,
        duplicates=tuple(duplicates),
        overlapping_pairs=tuple(overlaps),
        invalid_paths=tuple(invalid_paths),
        unverified_paths=tuple(e.path for e in entries_tuple),
        listing=listing,
    )


def graph_snapshot_to_lazy_listing(
    snapshot: DiscoverySnapshot,
    request_generation: int = 1,
) -> LazyFolderListing:
    """Bounded compatibility adapter preserving C5-A Graph snapshot authority limits."""
    drive_id = snapshot.drive_id or "unknown-drive"
    prov = (
        EvidenceProvenance.AUTHENTICATED
        if snapshot.identity_verified and snapshot.source_kind == "remote_live"
        else EvidenceProvenance.CACHED
        if snapshot.source_kind == "cached"
        else EvidenceProvenance.AMBIGUOUS
    )
    top_nodes = [n for n in snapshot.nodes if n.parent_path is None]
    entries = tuple(
        ProviderFolderEntry(
            parent_id="root",
            owning_drive_id=drive_id,
            folder_id=n.folder_id,
            name=n.name,
            path=n.path,
            child_count=n.child_count,
            is_shared_item=False,
            is_foreign_drive_alias=False,
            provenance=prov,
        )
        for n in top_nodes
    )
    if not snapshot.is_complete:
        status = InventoryStatus.PARTIAL
    elif len(snapshot.nodes) == 0:
        status = InventoryStatus.VERIFIED_EMPTY if snapshot.identity_verified else InventoryStatus.PARTIAL
    elif len(top_nodes) == len(snapshot.nodes) and snapshot.is_authoritative:
        status = InventoryStatus.TRAVERSAL_COMPLETE_FOR_PARENT
    elif snapshot.is_authoritative:
        status = InventoryStatus.AUTHORITATIVELY_COMPLETE
    else:
        status = InventoryStatus.PARTIAL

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
        is_recursive_snapshot=bool(
            snapshot.is_authoritative and status == InventoryStatus.AUTHORITATIVELY_COMPLETE
        ),
    )
