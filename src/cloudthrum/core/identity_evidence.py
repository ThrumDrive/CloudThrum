"""Provider-neutral, immutable identity evidence contracts for CloudThrum M2."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

_ALLOWED_DRIVE_TYPES = frozenset({"personal", "business", "documentLibrary"})
_ORGANIZATIONAL_DRIVE_TYPES = frozenset({"business", "documentLibrary"})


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


class TrustModel(Enum):
    """Trust model distinguishing cross-provider attestation from same-provider evidence."""

    CROSS_PROVIDER_INDEPENDENT = "cross_provider_independent"
    BACKEND_NATIVE_SAME_PROVIDER = "backend_native_same_provider"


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
    provider_profile_id: str = "default"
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
class VerifiedBindingContext:
    """Immutable verified resource, attester, and profile context for downstream checks."""

    cloud_environment: str
    effective_drive_id: str
    effective_root_item_id: str
    drive_type: str
    backend_attester: str
    backend_version: str
    discovery_attester: str
    discovery_version: str
    cloudthrum_profile_id: str
    backend_profile_id: str
    discovery_profile_id: str
    config_digest: str
    request_generation: int
    observed_at: datetime
    trust_model: TrustModel


@dataclass(frozen=True)
class IdentityMatchResult:
    """Result of comparing backend and discovery resource bindings."""

    resource_bound: bool
    policy_compliant: bool
    reason: str
    effective_provenance: EvidenceProvenance
    context: VerifiedBindingContext | None = None


def normalize_personal_drive_id(drive_id: str) -> str:
    """Normalize Microsoft personal-account 16-hex-char drive IDs (case-insensitive hex).

    Organizational/SharePoint drive IDs are opaque and must NOT use this helper.
    """
    if len(drive_id) == 16 and all(c in "0123456789abcdefABCDEF" for c in drive_id):
        return drive_id.lower()
    return drive_id


def _is_nonempty_str(val: object) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_invalid_timestamp(observed_at: object, now: datetime, max_age_seconds: float) -> bool:
    if not isinstance(observed_at, datetime):
        return True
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
    expected_cloudthrum_profile_id: str | None = None,
    expected_backend_profile_id: str | None = None,
    expected_discovery_profile_id: str | None = None,
    trust_model: TrustModel = TrustModel.CROSS_PROVIDER_INDEPENDENT,
    policy_status: OrganizationalPolicyStatus = OrganizationalPolicyStatus.NOT_APPLICABLE,
    max_age_seconds: float = 300.0,
    now: datetime | None = None,
    normalize_personal_ids: bool = False,
) -> IdentityMatchResult:
    """Compare backend and discovery resource bindings separately from organizational policy."""
    check_now = now if now is not None else datetime.now(timezone.utc)

    if (
        not _is_nonempty_str(local_profile.cloudthrum_profile_id)
        or not _is_nonempty_str(local_profile.provider_profile_id)
        or not _is_nonempty_str(local_profile.config_digest)
        or isinstance(local_profile.request_generation, bool)
        or not isinstance(local_profile.request_generation, int)
        or local_profile.request_generation <= 0
    ):
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Malformed local profile binding.",
            effective_provenance=EvidenceProvenance.UNAVAILABLE,
        )

    if (
        expected_cloudthrum_profile_id is not None
        and local_profile.cloudthrum_profile_id != expected_cloudthrum_profile_id
    ):
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="CloudThrum profile identity mismatch.",
            effective_provenance=EvidenceProvenance.AMBIGUOUS,
        )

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
        if _is_invalid_timestamp(b.observed_at, check_now, max_age_seconds):
            return IdentityMatchResult(
                resource_bound=False,
                policy_compliant=False,
                reason=f"{label} identity evidence is stale, future-dated, or lacks timezone.",
                effective_provenance=EvidenceProvenance.STALE,
            )
        if not (
            _is_nonempty_str(b.cloud_environment)
            and _is_nonempty_str(b.effective_drive_id)
            and _is_nonempty_str(b.effective_root_item_id)
            and _is_nonempty_str(b.drive_type)
            and _is_nonempty_str(b.attesting_provider)
            and _is_nonempty_str(b.attesting_version)
            and _is_nonempty_str(b.provider_profile_id)
        ):
            return IdentityMatchResult(
                resource_bound=False,
                policy_compliant=False,
                reason=f"{label} identity evidence is incomplete.",
                effective_provenance=EvidenceProvenance.UNAVAILABLE,
            )
        if b.drive_type not in _ALLOWED_DRIVE_TYPES:
            return IdentityMatchResult(
                resource_bound=False,
                policy_compliant=False,
                reason=f"Unsupported or unknown {label} drive_type: {b.drive_type!r}.",
                effective_provenance=EvidenceProvenance.AMBIGUOUS,
            )

    if (
        expected_backend_profile_id is not None
        and backend_binding.provider_profile_id != expected_backend_profile_id
    ):
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Backend profile identity mismatch.",
            effective_provenance=EvidenceProvenance.AMBIGUOUS,
        )
    if (
        expected_discovery_profile_id is not None
        and discovery_binding.provider_profile_id != expected_discovery_profile_id
    ):
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Discovery profile identity mismatch.",
            effective_provenance=EvidenceProvenance.AMBIGUOUS,
        )

    if trust_model == TrustModel.CROSS_PROVIDER_INDEPENDENT:
        if backend_binding.attesting_provider == discovery_binding.attesting_provider:
            return IdentityMatchResult(
                resource_bound=False,
                policy_compliant=False,
                reason="Independent cross-provider binding requires distinct attesters.",
                effective_provenance=EvidenceProvenance.AMBIGUOUS,
            )
    elif backend_binding.attesting_provider != discovery_binding.attesting_provider:
        return IdentityMatchResult(
            resource_bound=False,
            policy_compliant=False,
            reason="Same-provider trust model requires matching backend attester.",
            effective_provenance=EvidenceProvenance.AMBIGUOUS,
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

    is_org = backend_binding.drive_type in _ORGANIZATIONAL_DRIVE_TYPES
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

    oldest_observed = min(backend_binding.observed_at, discovery_binding.observed_at)
    ctx = VerifiedBindingContext(
        cloud_environment=backend_binding.cloud_environment,
        effective_drive_id=b_drive,
        effective_root_item_id=backend_binding.effective_root_item_id,
        drive_type=backend_binding.drive_type,
        backend_attester=backend_binding.attesting_provider,
        backend_version=backend_binding.attesting_version,
        discovery_attester=discovery_binding.attesting_provider,
        discovery_version=discovery_binding.attesting_version,
        cloudthrum_profile_id=local_profile.cloudthrum_profile_id,
        backend_profile_id=backend_binding.provider_profile_id,
        discovery_profile_id=discovery_binding.provider_profile_id,
        config_digest=local_profile.config_digest,
        request_generation=local_profile.request_generation,
        observed_at=oldest_observed,
        trust_model=trust_model,
    )
    return IdentityMatchResult(
        resource_bound=True,
        policy_compliant=policy_ok,
        reason=policy_reason,
        effective_provenance=EvidenceProvenance.AUTHENTICATED,
        context=ctx,
    )
