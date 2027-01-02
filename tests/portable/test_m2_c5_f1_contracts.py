"""M2-C5-F1 / R1 portable regressions for provider-neutral identity, discovery, and CLI."""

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
    TrustModel,
    evaluate_resource_and_profile_binding,
    normalize_personal_drive_id,
)
from cloudthrum.core.provider_adapters import (
    AbrauneggDiagnosticSnapshot,
    RcloneInvocationPolicy,
    RcloneInvocationSpec,
    build_rclone_lsjson_argv,
    parse_rclone_lsjson_payload,
    validate_rclone_scopes,
)


def _auth_binding(
    *,
    cloud: str = "global",
    drive_id: str = "ABCDEF0123456789",
    root_id: str = "root-1",
    drive_type: str = "personal",
    provenance: EvidenceProvenance = EvidenceProvenance.AUTHENTICATED,
    observed_at: datetime | None = None,
    provider: str = "backend-provider",
    profile_id: str = "prof-b",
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
        provider_profile_id=profile_id,
    )


def _valid_listing_bytes(
    *,
    entries: list[dict] | None = None,
    status: str = "traversal_complete_for_parent",
    generation: int = 1,
    continuation: str | None = None,
    drive_id: str = "ABCDEF0123456789",
    provider_name: str = "discovery-provider",
    observed_at: datetime | None = None,
    extra: dict | None = None,
) -> bytes:
    payload: dict = {
        "contract_version": CONTRACT_VERSION,
        "parent_id": "parent-1",
        "owning_drive_id": drive_id,
        "entries": entries
        if entries is not None
        else [
            {
                "parent_id": "parent-1",
                "owning_drive_id": drive_id,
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
        "observed_at": (observed_at or datetime.now(timezone.utc)).isoformat(),
        "continuation": continuation,
        "provider_name": provider_name,
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload).encode("utf-8")


def _bound_identity(now: datetime):
    local = LocalProfileBinding("ct-prof", "prof-b", "cfg-sha", 1)
    return evaluate_resource_and_profile_binding(
        _auth_binding(observed_at=now, provider="abraunegg", profile_id="prof-b"),
        _auth_binding(observed_at=now, provider="discovery-provider", profile_id="prof-d"),
        local,
        "cfg-sha",
        1,
        expected_cloudthrum_profile_id="ct-prof",
        expected_backend_profile_id="prof-b",
        expected_discovery_profile_id="prof-d",
        now=now,
    )


class M2C5F1ContractsTests(unittest.TestCase):
    def test_identity_match_mismatches_normalization_and_org_policy_separation(self) -> None:
        now = datetime.now(timezone.utc)
        local = LocalProfileBinding("ct-prof", "prof-b", "cfg-sha", 1)

        res = _bound_identity(now)
        self.assertTrue(res.resource_bound)
        self.assertTrue(res.policy_compliant)
        self.assertIsNotNone(res.context)
        self.assertEqual(res.context.effective_drive_id, "ABCDEF0123456789")

        # Personal hex normalization works only when explicitly enabled for personal drives.
        res_hex = evaluate_resource_and_profile_binding(
            _auth_binding(drive_id="abcdef0123456789", observed_at=now, provider="a"),
            _auth_binding(drive_id="ABCDEF0123456789", observed_at=now, provider="b"),
            local,
            "cfg-sha",
            1,
            now=now,
            normalize_personal_ids=True,
        )
        self.assertTrue(res_hex.resource_bound)

        # Organizational drive IDs are NOT normalized even when normalize_personal_ids=True.
        res_org_case = evaluate_resource_and_profile_binding(
            _auth_binding(drive_id="b!OrgDriveA", drive_type="business", observed_at=now, provider="a"),
            _auth_binding(drive_id="b!orgdrivea", drive_type="business", observed_at=now, provider="b"),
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
            _auth_binding(drive_id="b!OrgDriveA", drive_type="business", observed_at=now, provider="a"),
            _auth_binding(drive_id="b!OrgDriveA", drive_type="business", observed_at=now, provider="b"),
            local,
            "cfg-sha",
            1,
            policy_status=OrganizationalPolicyStatus.UNKNOWN,
            now=now,
        )
        self.assertTrue(res_org_unknown.resource_bound)
        self.assertFalse(res_org_unknown.policy_compliant)
        self.assertEqual(normalize_personal_drive_id("ABCDEF0123456789"), "abcdef0123456789")

    def test_identity_rejects_unknown_drive_type_future_timestamp_same_attester_and_profile_mismatch(self) -> None:
        now = datetime.now(timezone.utc)
        local = LocalProfileBinding("ct-prof", "prof-b", "cfg-sha", 1)

        # Unknown drive type rejected.
        self.assertFalse(
            evaluate_resource_and_profile_binding(
                _auth_binding(drive_type="mystery", observed_at=now, provider="a"),
                _auth_binding(drive_type="mystery", observed_at=now, provider="b"),
                local,
                "cfg-sha",
                1,
                now=now,
            ).resource_bound
        )

        # Future-dated observation rejected.
        self.assertFalse(
            evaluate_resource_and_profile_binding(
                _auth_binding(observed_at=now, provider="a"),
                _auth_binding(observed_at=now + timedelta(seconds=30), provider="b"),
                local,
                "cfg-sha",
                1,
                now=now,
            ).resource_bound
        )

        # Same attester rejected under CROSS_PROVIDER_INDEPENDENT, allowed under BACKEND_NATIVE_SAME_PROVIDER.
        self.assertFalse(
            evaluate_resource_and_profile_binding(
                _auth_binding(observed_at=now, provider="same"),
                _auth_binding(observed_at=now, provider="same"),
                local,
                "cfg-sha",
                1,
                trust_model=TrustModel.CROSS_PROVIDER_INDEPENDENT,
                now=now,
            ).resource_bound
        )
        self.assertTrue(
            evaluate_resource_and_profile_binding(
                _auth_binding(observed_at=now, provider="same"),
                _auth_binding(observed_at=now, provider="same"),
                local,
                "cfg-sha",
                1,
                trust_model=TrustModel.BACKEND_NATIVE_SAME_PROVIDER,
                now=now,
            ).resource_bound
        )

        # Mismatched expected profile identities rejected.
        self.assertFalse(
            evaluate_resource_and_profile_binding(
                _auth_binding(observed_at=now, provider="a", profile_id="wrong-b"),
                _auth_binding(observed_at=now, provider="b", profile_id="prof-d"),
                local,
                "cfg-sha",
                1,
                expected_backend_profile_id="prof-b",
                now=now,
            ).resource_bound
        )

    def test_classifier_rejects_unrelated_listing_mismatched_gen_unrelated_entry_and_empty_authorizing(self) -> None:
        now = datetime.now(timezone.utc)
        bound = _bound_identity(now)

        # Listing from another drive -> PREVIEW_ONLY.
        wrong_drive = parse_validated_lazy_listing(
            _valid_listing_bytes(drive_id="OTHER-DRIVE", observed_at=now),
            expected_generation=1,
        )
        self.assertEqual(
            classify_discovery_evidence(bound, wrong_drive, wrong_drive.entries[0], True, now=now).tier,
            EvidenceTier.PREVIEW_ONLY,
        )

        # Listing from another request generation -> PREVIEW_ONLY.
        wrong_gen = parse_validated_lazy_listing(
            _valid_listing_bytes(generation=99, observed_at=now),
            expected_generation=99,
        )
        self.assertEqual(
            classify_discovery_evidence(bound, wrong_gen, wrong_gen.entries[0], True, now=now).tier,
            EvidenceTier.PREVIEW_ONLY,
        )

        # Selected entry absent from validated listing -> PREVIEW_ONLY.
        good_listing = parse_validated_lazy_listing(_valid_listing_bytes(observed_at=now), expected_generation=1)
        unrelated_entry = parse_validated_lazy_listing(
            _valid_listing_bytes(
                entries=[
                    {
                        "parent_id": "parent-1",
                        "owning_drive_id": "ABCDEF0123456789",
                        "folder_id": "f-other",
                        "name": "Other",
                        "path": "/Other",
                        "child_count": 0,
                        "is_shared_item": False,
                        "is_foreign_drive_alias": False,
                        "provenance": "authenticated",
                    }
                ],
                observed_at=now,
            ),
            expected_generation=1,
        ).entries[0]
        self.assertEqual(
            classify_discovery_evidence(bound, good_listing, unrelated_entry, True, now=now).tier,
            EvidenceTier.PREVIEW_ONLY,
        )

        # Empty listing cannot reach APPLY_AUTHORIZING.
        empty_auth = parse_validated_lazy_listing(
            _valid_listing_bytes(entries=[], status="authoritatively_complete", observed_at=now),
            expected_generation=1,
        )
        self.assertEqual(
            classify_discovery_evidence(bound, empty_auth, config_and_rule_digests_verified=True, now=now).tier,
            EvidenceTier.PREVIEW_ONLY,
        )

    def test_parser_rejects_missing_provenance_bool_coercion_dup_keys_cross_page_dups_and_depth(self) -> None:
        # Missing provenance rejected (never defaults to authenticated).
        entry_no_prov = {
            "parent_id": "parent-1",
            "owning_drive_id": "ABCDEF0123456789",
            "folder_id": "f-1",
            "name": "Docs",
            "path": "/Docs",
            "child_count": 0,
        }
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(_valid_listing_bytes(entries=[entry_no_prov]), expected_generation=1)

        # String-valued boolean & boolean-valued child_count rejected.
        entry_str_bool = {**entry_no_prov, "provenance": "authenticated", "is_shared_item": "true"}
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(_valid_listing_bytes(entries=[entry_str_bool]), expected_generation=1)

        entry_bool_count = {**entry_no_prov, "provenance": "authenticated", "child_count": True}
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(_valid_listing_bytes(entries=[entry_bool_count]), expected_generation=1)

        # Duplicate JSON keys rejected.
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(b'{"a": 1, "a": 2}', expected_generation=1)

        # Excessive nesting depth rejected.
        deep = b"[" * 20 + b"1" + b"]" * 20
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(deep, expected_generation=1)

        # Credential-bearing field rejected without leaking field name or value.
        secret_val = "SECRET_VAL_XYZ"
        with self.assertRaises(ContractValidationError) as ctx:
            parse_validated_lazy_listing(
                _valid_listing_bytes(extra={"access_token": secret_val}),
                expected_generation=1,
            )
        self.assertNotIn(secret_val, str(ctx.exception))
        self.assertNotIn("access_token", str(ctx.exception))

        # Contradictory complete status with unresolved continuation rejected.
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(
                _valid_listing_bytes(status="authoritatively_complete", continuation="next-page"),
                expected_generation=1,
            )

        # Cross-page duplicate folder IDs and cross-page Unicode collisions rejected/detected.
        seen_ids: set[str] = set()
        seen_names: dict[str, str] = {}
        parse_validated_lazy_listing(
            _valid_listing_bytes(
                entries=[{**entry_no_prov, "folder_id": "f-1", "name": "Cafe\u0301", "path": "/Cafe\u0301", "provenance": "authenticated"}],
                status="partial",
                continuation="p2",
            ),
            expected_generation=1,
            seen_folder_ids=seen_ids,
            seen_name_keys=seen_names,
        )
        with self.assertRaises(ContractValidationError):
            parse_validated_lazy_listing(
                _valid_listing_bytes(
                    entries=[{**entry_no_prov, "folder_id": "f-1", "name": "Other", "path": "/Other", "provenance": "authenticated"}],
                ),
                expected_generation=1,
                seen_folder_ids=seen_ids,
            )
        p2_coll = parse_validated_lazy_listing(
            _valid_listing_bytes(
                entries=[{**entry_no_prov, "folder_id": "f-2", "name": "caf\u00e9", "path": "/caf\u00e9", "provenance": "authenticated"}],
            ),
            expected_generation=1,
            seen_folder_ids=seen_ids,
            seen_name_keys=seen_names,
        )
        self.assertTrue(p2_coll.collisions)

    def test_evidence_classifier_tiers_and_apply_permanently_disabled(self) -> None:
        now = datetime.now(timezone.utc)
        bound = _bound_identity(now)
        listing = parse_validated_lazy_listing(_valid_listing_bytes(observed_at=now), expected_generation=1)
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
            _valid_listing_bytes(status="authoritatively_complete", observed_at=now), expected_generation=1
        )
        # Single-parent lazy listing without is_recursive_snapshot=True cannot reach APPLY_AUTHORIZING.
        self.assertEqual(
            classify_discovery_evidence(bound, auth_listing, config_and_rule_digests_verified=True, now=now).tier,
            EvidenceTier.PREVIEW_ONLY,
        )
        # Only a recursive snapshot listing reaches theoretical APPLY_AUTHORIZING (still operational_apply_allowed=False).
        rec_listing = type(auth_listing)(**{**auth_listing.__dict__, "is_recursive_snapshot": True})
        full_tier = classify_discovery_evidence(
            bound,
            rec_listing,
            config_and_rule_digests_verified=True,
            now=now,
        )
        self.assertEqual(full_tier.tier, EvidenceTier.APPLY_AUTHORIZING)
        self.assertFalse(full_tier.operational_apply_allowed)

        with self.assertRaises(ValueError):
            EvidenceClassification(EvidenceTier.APPLY_AUTHORIZING, (), operational_apply_allowed=True)

    def test_rclone_structured_invocation_scopes_and_unattested_lsjson_parser(self) -> None:
        policy = RcloneInvocationPolicy()
        good_spec = RcloneInvocationSpec(
            executable="rclone",
            remote_name="cloudthrum_ro",
            parent_path="/Documents",
            config_path=Path("/etc/cloudthrum/rclone-ro.conf"),
        )
        argv = build_rclone_lsjson_argv(policy, good_spec, ("Files.Read", "offline_access"))
        self.assertEqual(
            argv,
            ("rclone", "lsjson", "--config", "/etc/cloudthrum/rclone-ro.conf", "--dirs-only", "--max-depth", "1", "cloudthrum_ro:Documents"),
        )

        # Reject alternate remote, alternate config, option injection in path, env override, unexpected OAuth grants.
        for bad_spec in (
            RcloneInvocationSpec("rclone", "other_remote", "/Docs", Path("/etc/cloudthrum/rclone-ro.conf")),
            RcloneInvocationSpec("rclone", "cloudthrum_ro", "/Docs", Path("/tmp/evil.conf")),
            RcloneInvocationSpec("rclone", "cloudthrum_ro", "-flag-injection", Path("/etc/cloudthrum/rclone-ro.conf")),
            RcloneInvocationSpec("rclone", "cloudthrum_ro", "/Docs", Path("/etc/cloudthrum/rclone-ro.conf"), env_overrides={"RCLONE_CONFIG": "/tmp/x"}),
        ):
            with self.assertRaises(ContractValidationError):
                build_rclone_lsjson_argv(policy, bad_spec, ("Files.Read",))

        for bad_grants in (("Files.Read", "Mail.Read"), ("Files.ReadWrite",), ("Sites.Read.All",), None):
            with self.assertRaises(ContractValidationError):
                validate_rclone_scopes(policy, bad_grants)

        # Nonempty rclone lsjson never promotes caller drive ID to AUTHENTICATED.
        rclone_json = json.dumps(
            [{"Path": "Docs", "Name": "Docs", "Size": -1, "MimeType": "inode/directory", "ModTime": "2027-01-01T00:00:00Z", "IsDir": True, "ID": "id-1"}]
        ).encode("utf-8")
        parsed = parse_rclone_lsjson_payload(rclone_json, "/", "root", "caller-drv", 1, 1)
        self.assertEqual(parsed.status, InventoryStatus.PARTIAL)
        self.assertEqual(parsed.entries[0].provenance, EvidenceProvenance.CACHED)

        # Unexpected RemoteItem field rejected under strict lsjson schema.
        with self.assertRaises(ContractValidationError):
            parse_rclone_lsjson_payload(
                json.dumps([{"Path": "S", "Name": "S", "IsDir": True, "ID": "1", "RemoteItem": {"driveId": "x"}}]).encode("utf-8"),
                "/",
                "root",
                "caller-drv",
                1,
                1,
            )

        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ContractValidationError):
            parse_rclone_lsjson_payload(rclone_json, "/", "root", "caller-drv", 1, 1, cancel_event=cancel)

        diag = AbrauneggDiagnosticSnapshot(
            "drv-1", "root-1", "personal", "global", datetime.now(timezone.utc)
        ).to_resource_binding()
        self.assertIsNotNone(diag)
        self.assertEqual(diag.provenance, EvidenceProvenance.CACHED)

    def test_manual_fallback_preserves_existing_rules_and_graph_adapter_preserves_authority(self) -> None:
        preview = build_manual_fallback_listing(
            manual_paths=("/NewFolder", "/Documents", "/Documents", "/Bad*Path"),
            existing_rules=("/Documents", "/KeepMe"),
            proposed_removals=(),
        )
        self.assertEqual(preview.existing_rules, ("/Documents", "/KeepMe"))
        self.assertEqual(preview.proposed_additions, ("/NewFolder",))
        self.assertEqual(preview.duplicates, ("/Documents",))
        self.assertEqual(len(preview.invalid_paths), 1)
        self.assertIn("/KeepMe", preview.unverified_paths)

        # Single-parent Graph snapshot must NOT be promoted to AUTHORITATIVELY_COMPLETE.
        single_parent_snap = DiscoverySnapshot(
            nodes=(RemoteFolderNode("1", "Documents", "/Documents", None, True, 0),),
            source_kind="remote_live",
            fetched_at=datetime.now(timezone.utc),
            is_complete=True,
            account_id="a1",
            drive_id="d1",
            identity_verified=True,
        )
        lazy = graph_snapshot_to_lazy_listing(single_parent_snap)
        self.assertEqual(lazy.status, InventoryStatus.TRAVERSAL_COMPLETE_FOR_PARENT)
        self.assertFalse(lazy.is_recursive_snapshot)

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
