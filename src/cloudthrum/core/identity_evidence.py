"""Provider-neutral, immutable identity evidence contracts for CloudThrum M2."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum


class EvidenceProvenance(Enum):
    """Source and trustworthiness classification for identity/inventory evidence."""

    AUTHENTICATED = "authenticated"
    CONFIGURED = "configured"
    CACHED = "cached"
    UNAVAILABLE = "unavailable"
    STALE = "stale"
    AMBIGUOUS = "ambiguous"


class OrganizationalPolicyStatus(Enum):
    """Organizational/tenant policy determination, separate from resource binding."""

    NOT_APPLICABLE = "not_applicable"
    COMPLIANT = "compliant"
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AuthenticatedResourceBinding:
    """Immutable authenticated resource-binding core."""

    cloud_environment: str
    effective_drive_id: str
    effective_root_item_id: str
    drive_type: str
    observed_at: datetime
    attesting_provider: str
    attesting_version: str
    provenance: EvidenceProvenance
    principal_id: str | None = None
    principal_upn: str | None = None
    tenant_id: str | None = None


@dataclass(frozen=True)
class LocalProfileBinding:
    """Local CloudThrum profile and request-generation binding."""

    cloudthrum_profile_id: str
    provider_profile_id: str
    config_digest: str
    request_generation: int


@dataclass(frozen=True)
class IdentityMatchResult:
    """Result of comparing backend and discovery resource bindings."""

    resource_bound: bool
    policy_compliant: bool
    reason: str
    effective_provenance: EvidenceProvenance


def normalize_personal_drive_id(drive_id: str) -> str:
    """Normalize Microsoft personal-account 16-hex-char drive IDs (case-insensitive hex).

    Organizational/SharePoint drive IDs are opaque and must NOT use this helper.
    """
    stripped = drive_id.strip()
    if len(stripped) == 16 and all(c in "0123456789abcdefABCDEF" for c in stripped):
        return stripped.lower()
    return stripped


def _is_stale(observed_at: datetime, now: datetime, max_age_seconds: float) -> bool:
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        return True
    age = (now - observed_at).total_seconds()
    return age < 0 or age > max_age_seconds


def evaluate_resource_and_profile_binding(
    backend_binding: AuthenticatedResourceBinding | None,
    discovery_binding: AuthenticatedResourceBinding | None,
    local_profile: LocalProfileBinding,
    expected_config_digest: str,
    expected_request_generation: int,
    policy_status: OrganizationalPolicyStatus = OrganizationalPolicyStatus.NOT_APPLICABLE,
    max_age_seconds: float = 300.0,
    now: datetime | None = None,
    normalize_personal_ids: bool = False,
) -> IdentityMatchResult:
    """Compare backend and discovery resource bindings separately from organizational policy."""
    check_now = now if now is not None else datetime.now(timezone.utc)

    if local_profile.config_digest != expected_config_digest:
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Local profile configuration digest changed.",
            effective_provenance=EvidenceProvenance.STALE,
        )
    if local_profile.request_generation != expected_request_generation:
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Stale request generation.",
            effective_provenance=EvidenceProvenance.STALE,
        )

    if backend_binding is None or discovery_binding is None:
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Missing backend or discovery identity evidence.",
            effective_provenance=EvidenceProvenance.UNAVAILABLE,
        )

    for label, b in (("backend", backend_binding), ("discovery", discovery_binding)):
        if b.provenance != EvidenceProvenance.AUTHENTICATED:
            return IdentityMatchResult(
                resource_bound=False,
                policy_compliant=False,
                reason=f"{label} identity provenance is {b.provenance.value}, not authenticated.",
                effective_provenance=b.provenance,
            )
        if _is_stale(b.observed_at, check_now, max_age_seconds):
            return IdentityMatchResult(
                resource_bound=False,
                policy_compliant=False,
                reason=f"{label} identity evidence is stale or lacks timezone.",
                effective_provenance=EvidenceProvenance.STALE,
            )
        if not (
            b.cloud_environment
            and b.effective_drive_id
            and b.effective_root_item_id
            and b.drive_type
            and b.attesting_provider
            and b.attesting_version
        ):
            return IdentityMatchResult(
                resource_bound=False,
                policy_compliant=False,
                reason=f"{label} identity evidence is incomplete.",
                effective_provenance=EvidenceProvenance.UNAVAILABLE,
            )

    if backend_binding.cloud_environment != discovery_binding.cloud_environment:
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Cloud environment mismatch between backend and discovery.",
            effective_provenance=EvidenceProvenance.AMBIGUOUS,
        )
    if backend_binding.drive_type != discovery_binding.drive_type:
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Drive type mismatch between backend and discovery.",
            effective_provenance=EvidenceProvenance.AMBIGUOUS,
        )

    b_drive = backend_binding.effective_drive_id
    d_drive = discovery_binding.effective_drive_id
    if (
        normalize_personal_ids
        and backend_binding.drive_type == "personal"
        and discovery_binding.drive_type == "personal"
    ):
        b_drive = normalize_personal_drive_id(b_drive)
        d_drive = normalize_personal_drive_id(d_drive)

    if b_drive != d_drive:
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Effective drive ID mismatch.",
            effective_provenance=EvidenceProvenance.AMBIGUOUS,
        )
    if backend_binding.effective_root_item_id != discovery_binding.effective_root_item_id:
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Effective root item ID mismatch.",
            effective_provenance=EvidenceProvenance.AMBIGUOUS,
        )

    # Organizational policy is an independent determination.
    is_org = backend_binding.drive_type in ("business", "documentLibrary")
    if is_org:
        policy_ok = policy_status == OrganizationalPolicyStatus.COMPLIANT
        policy_reason = (
            "Resource bound and organizational policy compliant."
            if policy_ok
            else f"Resource bound, but organizational policy is {policy_status.value}."
        )
    else:
        policy_ok = policy_status in (
            OrganizationalPolicyStatus.NOT_APPLICABLE,
            OrganizationalPolicyStatus.COMPLIANT,
        )
        policy_reason = (
            "Resource bound."
            if policy_ok
            else f"Resource bound, but policy is {policy_status.value}."
        )

    return IdentityMatchResult(
        resource_bound=True,
        policy_compliant=policy_ok,
        reason=policy_reason,
        effective_provenance=EvidenceProvenance.AUTHENTICATED,
    )
