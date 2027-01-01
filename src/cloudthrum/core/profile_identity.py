"""Distinguished account/drive identity evidence for OneDrive profiles."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from cloudthrum.core.graph_auth import VerifiedAccountIdentity


class IdentityTrustLevel(Enum):
    """Provenance of profile/account identity evidence."""

    UNBOUND = "unbound"
    OWNER_CONFIRMED = "owner_confirmed"
    GRAPH_VERIFIED = "graph_verified"
    BACKEND_VERIFIED = "backend_verified"


@dataclass(frozen=True)
class ProfileIdentityStatus:
    """Explicit separation of Graph-verified vs backend-verified drive identity."""

    graph_identity: VerifiedAccountIdentity | None
    backend_drive_id: str | None
    backend_trust: IdentityTrustLevel
    summary: str

    @property
    def is_operationally_bound(self) -> bool:
        """True only when both Graph and independent backend identity match."""
        return (
            self.graph_identity is not None
            and self.backend_trust == IdentityTrustLevel.BACKEND_VERIFIED
            and bool(self.backend_drive_id)
            and self.graph_identity.drive_id == self.backend_drive_id
        )


def evaluate_profile_identity_status(
    graph_identity: VerifiedAccountIdentity | None,
    backend_drive_id: str | None = None,
    backend_trust: IdentityTrustLevel = IdentityTrustLevel.UNBOUND,
) -> ProfileIdentityStatus:
    """Evaluate binding status; owner confirmation alone never authorizes Apply."""
    if graph_identity is None:
        return ProfileIdentityStatus(
            graph_identity=None,
            backend_drive_id=backend_drive_id,
            backend_trust=backend_trust,
            summary="Graph discovery not connected.",
        )

    if backend_trust == IdentityTrustLevel.BACKEND_VERIFIED and backend_drive_id:
        if graph_identity.drive_id == backend_drive_id:
            return ProfileIdentityStatus(
                graph_identity=graph_identity,
                backend_drive_id=backend_drive_id,
                backend_trust=IdentityTrustLevel.BACKEND_VERIFIED,
                summary=f"Bound: {graph_identity.user_principal_name} ({graph_identity.drive_id})",
            )
        return ProfileIdentityStatus(
            graph_identity=graph_identity,
            backend_drive_id=backend_drive_id,
            backend_trust=IdentityTrustLevel.BACKEND_VERIFIED,
            summary="Account mismatch between Graph discovery and OneDrive profile.",
        )

    return ProfileIdentityStatus(
        graph_identity=graph_identity,
        backend_drive_id=backend_drive_id,
        backend_trust=backend_trust,
        summary=(
            f"Read-only discovery connected as {graph_identity.user_principal_name} "
            "(Unbound: backend drive identity not independently verified; Apply disabled)."
        ),
    )
