"""M2-C5-F1 portable regressions for provider-neutral identity, discovery, and CLI entry points."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cloudthrum.core.discovery import DiscoverySnapshot, RemoteFolderNode
from cloudthrum.core.discovery_contracts import (
    CONTRACT_VERSION,
    ContractValidationError,
    EvidenceClassification,
    EvidenceTier,
    InventoryStatus,
    build_manual_fallback_listing,
    classify_discovery_evidence,
    graph_snapshot_to_lazy_listing,
    parse_validated_lazy_listing,
)
from cloudthrum.core.identity_evidence import (
    AuthenticatedResourceBinding,
    EvidenceProvenance,
    LocalProfileBinding,
    OrganizationalPolicyStatus,
    evaluate_resource_and_profile_binding,
    normalize_personal_drive_id,
)
from cloudthrum.core.provider_adapters import (
    AbrauneggDiagnosticSnapshot,
    RcloneInvocationPolicy,
    parse_rclone_lsjson_payload,
    validate_rclone_policy_and_command,
)


def _auth_binding(
    *,
    cloud: str = "global",
    drive_id: str = "ABCDEF0123456789",
    root_id: str = "root-1",
    drive_type: str = "personal",
    provenance: EvidenceProvenance = EvidenceProvenance.AUTHENTICATED,
    observed_at: datetime | None = None,
    provider: str = "test-provider",
) -> AuthenticatedResourceBinding:
    return AuthenticatedResourceBinding(
        cloud_environment=cloud,
        effective_drive_id=drive_id,
        effective_root_item_id=root_id,
        drive_type=drive_type,
        observed_at=observed_at or datetime.now(timezone.utc),
        attesting_provider=provider,
        attesting_version="1.0",
        provenance=provenance,
    )


def _valid_listing_bytes(
    *,
    entries: list[dict] | None = None,
    status: str = "traversal_complete_for_parent",
    generation: int = 1,
    continuation: str | None = None,
    extra: dict | None = None,
) -> bytes:
    payload: dict = {
        "contract_version": CONTRACT_VERSION,
        "parent_id": "parent-1",
        "owning_drive_id": "drv-1",
        "entries": entries
        if entries is not None
        else [
            {
                "parent_id": "parent-1",
                "owning_drive_id": "drv-1",
                "folder_id": "f-1",
                "name": "Documents",
                "path": "/Documents",
                "child_count": 3,
                "is_shared_item": False,
                "is_foreign_drive_alias": False,
                "provenance": "authenticated",
            }
        ],
        "status": status,
        "request_generation": generation,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "continuation": continuation,
        "provider_name": "synthetic",
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload).encode("utf-8")


class M2C5F1ContractsTests(unittest.TestCase):
    def test_identity_match_mismatches_normalization_and_org_policy_separation(self) -> None:
        now = datetime.now(timezone.utc)
        local = LocalProfileBinding("prof-1", "onedrive", "cfg-sha", 1)

        # Exact match for personal drive.
        res = evaluate_resource_and_profile_binding(
            _auth_binding(observed_at=now),
            _auth_binding(observed_at=now),
            local,
            "cfg-sha",
            1,
            now=now,
        )
        self.assertTrue(res.resource_bound)
        self.assertTrue(res.policy_compliant)

        # Personal hex normalization works only when explicitly enabled for personal drives.
        res_hex = evaluate_resource_and_profile_binding(
            _auth_binding(drive_id="abcdef0123456789", observed_at=now),
            _auth_binding(drive_id="ABCDEF0123456789", observed_at=now),
            local,
            "cfg-sha",
            1,
            now=now,
            normalize_personal_ids=True,
        )
        self.assertTrue(res_hex.resource_bound)

        # Organizational drive IDs are NOT normalized even when normalize_personal_ids=True.
        res_org_case = evaluate_resource_and_profile_binding(
            _auth_binding(drive_id="b!OrgDriveA", drive_type="business", observed_at=now),
            _auth_binding(drive_id="b!orgdrivea", drive_type="business", observed_at=now),
            local,
            "cfg-sha",
            1,
            policy_status=OrganizationalPolicyStatus.COMPLIANT,
            now=now,
            normalize_personal_ids=True,
        )
        self.assertFalse(res_org_case.resource_bound)

        # Matching drive/root on business drive does NOT establish org policy compliance.
        res_org_unknown = evaluate_resource_and_profile_binding(
            _auth_binding(drive_id="b!OrgDriveA", drive_type="business", observed_at=now),
            _auth_binding(drive_id="b!OrgDriveA", drive_type="business", observed_at=now),
            local,
            "cfg-sha",
            1,
            policy_status=OrganizationalPolicyStatus.UNKNOWN,
            now=now,
        )
        self.assertTrue(res_org_unknown.resource_bound)
        self.assertFalse(res_org_unknown.policy_compliant)

        # Individual mismatches, configured-vs-attested, missing, and stale evidence.
        for bad_kwargs in (
            {"cloud": "usgov"},
            {"root_id": "other-root"},
            {"drive_type": "business"},
            {"provenance": EvidenceProvenance.CONFIGURED},
            {"observed_at": now - timedelta(seconds=600)},
        ):
            r = evaluate_resource_and_profile_binding(
                _auth_binding(observed_at=now),
                _auth_binding(**{"observed_at": now, **bad_kwargs}),
                local,
                "cfg-sha",
                1,
                now=now,
            )
            self.assertFalse(r.resource_bound)

        self.assertFalse(
            evaluate_resource_and_profile_binding(
                None, _auth_binding(observed_at=now), local, "cfg-sha", 1, now=now
            ).resource_bound
        )
        self.assertEqual(normalize_personal_drive_id("ABCDEF0123456789"), "abcdef0123456789")

    def test_lazy_listing_validation_cycles_collisions_and_credential_rejection(self) -> None:
        # Credential-bearing key rejected without leaking secret value.
        secret_val = "SUPER_SECRET_SHOULD_NOT_LEAK"
        with self.assertRaises(ContractValidationError) as ctx:
            parse_validated_lazy_listing(
                _valid_listing_bytes(extra={"access_token": secret_val}),
                expected_generation=1,
            )
        self.assertNotIn(secret_val, str(ctx.exception))

        # Duplicate IDs rejected.
        dup_entry = {
            "parent_id": "parent-1",
            "owning_drive_id": "drv-1",
            "folder_id": "f-1",
            "name": "A",
            "path": "/A",
            "child_count": 0,
            "is_shared_item": False,
            "is_foreign_drive_alias": False,
            "provenance": "authenticated",
        }
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(
                _valid_listing_bytes(entries=[dup_entry, dup_entry]),
                expected_generation=1,
            )

        # Pagination cycles & foreign-host continuations rejected.
        seen = {"page-2"}
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(
                _valid_listing_bytes(continuation="page-2"),
                expected_generation=1,
                seen_continuations=seen,
            )
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(
                _valid_listing_bytes(continuation="https://evil.example/next"),
                expected_generation=1,
                expected_continuation_host="graph.microsoft.com",
            )

        # Unicode NFC/NFD and case collisions detected.
        e1 = {**dup_entry, "folder_id": "f-1", "name": "Cafe\u0301", "path": "/Cafe\u0301"}
        e2 = {**dup_entry, "folder_id": "f-2", "name": "caf\u00e9", "path": "/caf\u00e9"}
        coll = parse_validated_lazy_listing(
            _valid_listing_bytes(entries=[e1, e2]),
            expected_generation=1,
        )
        self.assertTrue(coll.collisions)

        # Cancellation and malformed payload rejected.
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(
                _valid_listing_bytes(), expected_generation=1, cancelled=True
            )
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(b"{not-json", expected_generation=1)

    def test_evidence_classifier_tiers_and_apply_permanently_disabled(self) -> None:
        now = datetime.now(timezone.utc)
        local = LocalProfileBinding("prof-1", "onedrive", "cfg-sha", 1)
        bound = evaluate_resource_and_profile_binding(
            _auth_binding(observed_at=now),
            _auth_binding(observed_at=now),
            local,
            "cfg-sha",
            1,
            now=now,
        )
        listing = parse_validated_lazy_listing(_valid_listing_bytes(), expected_generation=1)
        parent_tier = classify_discovery_evidence(
            bound,
            listing,
            selected_entry=listing.entries[0],
            parent_rule_covers_descendants_acknowledged=True,
            now=now,
        )
        self.assertEqual(parent_tier.tier, EvidenceTier.APPLY_PARENT_RULE_ONLY)
        self.assertFalse(parent_tier.operational_apply_allowed)

        auth_listing = parse_validated_lazy_listing(
            _valid_listing_bytes(status="authoritatively_complete"), expected_generation=1
        )
        full_tier = classify_discovery_evidence(
            bound,
            auth_listing,
            config_and_rule_digests_verified=True,
            now=now,
        )
        self.assertEqual(full_tier.tier, EvidenceTier.APPLY_AUTHORIZING)
        self.assertFalse(full_tier.operational_apply_allowed)

        with self.assertRaises(ValueError):
            EvidenceClassification(EvidenceTier.APPLY_AUTHORIZING, (), operational_apply_allowed=True)

    def test_synthetic_rclone_adapter_policy_and_abraunegg_diagnostics(self) -> None:
        policy = RcloneInvocationPolicy()
        # Valid reduced-scope policy + fixed lsjson command passes.
        validate_rclone_policy_and_command(
            policy,
            ("rclone", "lsjson", "--dirs-only", "cloudthrum_ro:"),
            ("Files.Read", "offline_access"),
        )
        # Broad cached grant, SharePoint .default, and forbidden commands fail.
        for bad_scopes in (("Files.ReadWrite",), ("User.Read",), None):
            with self.assertRaises(ContractValidationError):
                validate_rclone_policy_and_command(
                    policy,
                    ("rclone", "lsjson", "cloudthrum_ro:"),
                    bad_scopes,
                )
        with self.assertRaises(ContractValidationError):
            validate_rclone_policy_and_command(
                RcloneInvocationPolicy(allow_sharepoint_default_scope=True),
                ("rclone", "lsjson", "cloudthrum_ro:"),
                ("Files.Read",),
            )
        with self.assertRaises(ContractValidationError):
            validate_rclone_policy_and_command(
                policy,
                ("rclone", "sync", "cloudthrum_ro:", "/tmp/out"),
                ("Files.Read",),
            )

        # Empty rclone lsjson is PARTIAL (ambiguous empty drive / OneNote omissions), never VERIFIED_EMPTY.
        empty_res = parse_rclone_lsjson_payload(b"[]", "/", "root", "drv-1", 1, 1)
        self.assertEqual(empty_res.status, InventoryStatus.PARTIAL)

        # Foreign-drive alias + stale/cancelled fencing.
        rclone_json = json.dumps(
            [
                {
                    "Path": "Shared",
                    "Name": "Shared",
                    "IsDir": True,
                    "ID": "id-1",
                    "RemoteItem": {"driveId": "foreign-drv"},
                }
            ]
        ).encode("utf-8")
        parsed = parse_rclone_lsjson_payload(rclone_json, "/", "root", "drv-1", 2, 2)
        self.assertTrue(parsed.entries[0].is_foreign_drive_alias)
        with self.assertRaises(ContractValidationError):
            parse_rclone_lsjson_payload(rclone_json, "/", "root", "drv-1", 1, 2)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ContractValidationError):
            parse_rclone_lsjson_payload(
                rclone_json, "/", "root", "drv-1", 2, 2, cancel_event=cancel
            )

        # Abraunegg diagnostic snapshot never promotes to AUTHENTICATED.
        diag = AbrauneggDiagnosticSnapshot(
            "drv-1", "root-1", "personal", "global", datetime.now(timezone.utc)
        ).to_resource_binding()
        self.assertIsNotNone(diag)
        self.assertEqual(diag.provenance, EvidenceProvenance.CACHED)

    def test_manual_fallback_and_graph_compat_adapter(self) -> None:
        manual = build_manual_fallback_listing(("/Documents", "/Documents", "/Work "), ("/Documents",))
        self.assertEqual(manual.status, InventoryStatus.UNAVAILABLE)
        self.assertEqual([e.path for e in manual.entries], ["/Documents", "/Work "])

        snap = DiscoverySnapshot(
            nodes=(RemoteFolderNode("1", "Documents", "/Documents", None, True, 0),),
            source_kind="remote_live",
            fetched_at=datetime.now(timezone.utc),
            is_complete=True,
            account_id="a1",
            drive_id="d1",
            identity_verified=True,
        )
        lazy = graph_snapshot_to_lazy_listing(snap)
        self.assertEqual(lazy.status, InventoryStatus.AUTHORITATIVELY_COMPLETE)

    def test_package_and_module_cli_entry_points_help(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
        for mod in ("cloudthrum", "cloudthrum.app"):
            proc = subprocess.run(
                [sys.executable, "-m", mod, "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("--read-only-qualification", proc.stdout)
            self.assertIn("--loopback-probe", proc.stdout)


if __name__ == "__main__":
    unittest.main()
