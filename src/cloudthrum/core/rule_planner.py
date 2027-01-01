"""Pure, independently testable synchronization-rule planning for M2."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from cloudthrum.core.discovery import DiscoverySnapshot, normalize_remote_folder_path

_UNSAFE_RULE_CHARS_RE = re.compile(r"[*?\[\]\\#\r\n\x00-\x1f]")


@dataclass(frozen=True)
class RulePlanResult:
    """Validated synchronization-rule plan with consequence summary."""

    ok: bool
    proposed_rules: tuple[str, ...]
    additions: tuple[str, ...]
    removals: tuple[str, ...]
    requires_resync: bool
    effective_scope_changed: bool
    warnings: tuple[str, ...]
    errors: tuple[str, ...]
    consequences: tuple[str, ...]
    remote_folder_bytes: int | None
    estimated_additional_download_bytes: int | None
    # Backwards-compatible alias for C1/C2 callers.
    estimated_added_bytes: int | None = None


def validate_m2_folder_rule_path(raw_path: str) -> tuple[str | None, str]:
    """Validate and normalize a folder path into OneDrive `sync_list` `/path/` format."""
    if raw_path.startswith("!") or raw_path.startswith("-"):
        return None, f"Exclusion rules are not permitted in positive folder selection: {raw_path!r}"
    norm = normalize_remote_folder_path(raw_path)
    if norm == "/" or not norm.startswith("/"):
        return None, f"Cannot select root '/' directly as a selective folder rule: {raw_path!r}"
    if ".." in norm.split("/"):
        return None, f"Path traversal ('..') is forbidden in folder rule: {raw_path!r}"
    if _UNSAFE_RULE_CHARS_RE.search(norm):
        return None, (
            f"Folder name contains unsupported wildcard or control characters: {raw_path!r}"
        )
    return f"{norm}/", ""


def _collapse_nested_rules(rules: list[str]) -> tuple[str, ...]:
    deduped: list[str] = []
    for rule in sorted(set(rules)):
        if any(rule.startswith(parent) for parent in deduped):
            continue
        deduped.append(rule)
    return tuple(deduped)


def plan_sync_rules(
    snapshot: DiscoverySnapshot | None,
    current_rules: tuple[str, ...] | list[str],
    selected_paths: set[str] | frozenset[str],
    blocked_exclusions: dict[str, str] | None = None,
    local_available_paths: set[str] | frozenset[str] | None = None,
    expected_config_sha256: str | None = None,
    actual_config_sha256: str | None = None,
    expected_sync_list_sha256: str | None = None,
    actual_sync_list_sha256: str | None = None,
    expected_account_id: str | None = None,
    expected_drive_id: str | None = None,
    require_authoritative_inventory: bool = False,
    now: datetime | None = None,
    max_inventory_age: timedelta = timedelta(hours=1),
) -> RulePlanResult:
    """Translate folder selections into safe `sync_list` rules and consequences."""
    errors: list[str] = []
    warnings: list[str] = []
    consequences: list[str] = []

    # Do not silently normalize or discard existing unsupported rules.
    current_norm: list[str] = []
    for raw_curr in current_rules:
        if not raw_curr or not raw_curr.strip():
            continue
        rule, err = validate_m2_folder_rule_path(raw_curr)
        if rule is None:
            errors.append(
                f"Existing sync_list contains an unsupported rule ({err}); "
                "cannot safely modify scope automatically."
            )
        else:
            current_norm.append(normalize_remote_folder_path(raw_curr))
    current_norm = sorted(set(current_norm))

    selected_norm = sorted(
        {normalize_remote_folder_path(p) for p in selected_paths if p}
    )

    if (
        expected_config_sha256 is not None
        and actual_config_sha256 is not None
        and expected_config_sha256 != actual_config_sha256
    ):
        errors.append(
            "Configuration changed externally since this plan was prepared. "
            "Refresh and review again before applying."
        )
    if (
        expected_sync_list_sha256 is not None
        and actual_sync_list_sha256 is not None
        and expected_sync_list_sha256 != actual_sync_list_sha256
    ):
        errors.append(
            "sync_list changed externally since this plan was prepared. "
            "Refresh and review again before applying."
        )

    if blocked_exclusions:
        errors.extend(blocked_exclusions.values())

    if require_authoritative_inventory:
        if not expected_account_id or not expected_drive_id:
            errors.append(
                "Verified account and drive identity binding is required before "
                "authorizing consequential synchronization changes."
            )
        if expected_config_sha256 is None or expected_sync_list_sha256 is None:
            errors.append(
                "Configuration and sync_list identity digests are required before "
                "authorizing consequential synchronization changes."
            )

    if snapshot is not None:
        if expected_account_id is not None and snapshot.account_id != expected_account_id:
            errors.append(
                "Remote folder inventory account does not match the active profile account."
            )
        if expected_drive_id is not None and snapshot.drive_id != expected_drive_id:
            errors.append(
                "Remote folder inventory drive does not match the active profile drive."
            )

    if snapshot is None or not snapshot.is_complete or not snapshot.nodes:
        if set(selected_norm) != set(current_norm) or require_authoritative_inventory:
            errors.append(
                "Remote folder inventory is empty or unavailable; refusing to modify "
                "existing synchronization selections."
            )
        else:
            warnings.append("Remote folder inventory is unavailable or incomplete.")
    else:
        check_now = now if now is not None else datetime.now(timezone.utc)
        if not snapshot.is_authoritative:
            msg = (
                f"Inventory provenance is '{snapshot.source_kind}' "
                f"(identity_verified={snapshot.identity_verified}); an authenticated live "
                "remote discovery is required before applying changes."
            )
            if require_authoritative_inventory:
                errors.append(msg)
            else:
                warnings.append(msg)
        if check_now - snapshot.fetched_at > max_inventory_age:
            msg = "Remote folder inventory is stale; refresh before applying changes."
            if require_authoritative_inventory:
                errors.append(msg)
            else:
                warnings.append(msg)

    validated_paths: list[str] = []
    lower_seen: dict[str, str] = {}
    for path in selected_norm:
        rule, err = validate_m2_folder_rule_path(path)
        if rule is None:
            errors.append(err)
            continue
        low = rule.lower()
        if low in lower_seen and lower_seen[low] != rule:
            errors.append(
                f"Case-colliding folder rules '{lower_seen[low]}' and '{rule}' "
                "are ambiguous on OneDrive."
            )
            continue
        lower_seen[low] = rule
        validated_paths.append(rule)

    if not validated_paths:
        errors.append(
            "No folders are selected. OneDrive treats an empty sync_list as full-account "
            "synchronization; stop monitoring instead of writing an empty sync_list."
        )

    proposed_rules = _collapse_nested_rules(validated_paths)
    current_effective = _collapse_nested_rules([f"{p}/" for p in current_norm])

    current_rule_set = set(current_effective)
    proposed_set = set(proposed_rules)
    additions = tuple(sorted(proposed_set - current_rule_set))
    removals = tuple(sorted(current_rule_set - proposed_set))
    effective_scope_changed = proposed_rules != current_effective
    requires_resync = effective_scope_changed

    if snapshot is not None and snapshot.is_complete and snapshot.nodes and additions:
        known_rules = {
            f"{normalize_remote_folder_path(n.path)}/" for n in snapshot.nodes
        }
        missing_additions = [r for r in additions if r not in known_rules]
        if missing_additions:
            msg = (
                "Selected folder(s) not present in verified remote inventory: "
                + ", ".join(missing_additions)
            )
            if require_authoritative_inventory:
                errors.append(msg)
            else:
                warnings.append(msg)

    local_avail_rules = (
        {f"{normalize_remote_folder_path(p)}/" for p in local_available_paths}
        if local_available_paths is not None
        else None
    )

    remote_bytes: int | None = None
    est_download_bytes: int | None = None
    if snapshot is not None and additions:
        size_by_rule = {
            f"{normalize_remote_folder_path(n.path)}/": n.size_bytes
            for n in snapshot.nodes
        }
        known_sizes = [size_by_rule.get(r) for r in additions]
        if all(isinstance(s, int) for s in known_sizes):
            remote_bytes = sum(s for s in known_sizes if s is not None)
            if local_avail_rules is not None:
                # Only estimate full download for folders not already known to exist locally.
                est_download_bytes = sum(
                    size_by_rule[r] or 0
                    for r in additions
                    if r not in local_avail_rules
                )

    if additions:
        if local_avail_rules is not None and any(r in local_avail_rules for r in additions):
            consequences.append(
                f"{len(additions)} folder(s) will be synchronized (some contents may already "
                "exist locally and will be reconciled rather than re-downloaded in full)."
            )
        else:
            consequences.append(
                f"{len(additions)} folder(s) will be downloaded/reconciled in your local sync folder."
            )
    if removals:
        consequences.append(
            f"{len(removals)} folder(s) will stop synchronizing. Remote cloud files will NOT "
            "be deleted, and existing local files are not automatically deleted."
        )
    if requires_resync:
        consequences.append(
            "Changing synchronized folders requires rebuilding the synchronization index "
            "(OneDrive v2.5.12 --resync)."
        )
    consequences.append("Loose files in the sync root remain excluded (sync_root_files=false).")

    return RulePlanResult(
        ok=len(errors) == 0,
        proposed_rules=proposed_rules,
        additions=additions,
        removals=removals,
        requires_resync=requires_resync,
        effective_scope_changed=effective_scope_changed,
        warnings=tuple(warnings),
        errors=tuple(errors),
        consequences=tuple(consequences),
        remote_folder_bytes=remote_bytes,
        estimated_additional_download_bytes=est_download_bytes,
        estimated_added_bytes=remote_bytes,
    )
