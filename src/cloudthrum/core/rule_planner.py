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
    warnings: tuple[str, ...]
    errors: tuple[str, ...]
    consequences: tuple[str, ...]
    estimated_added_bytes: int | None


def validate_m2_folder_rule_path(raw_path: str) -> tuple[str | None, str]:
    """Validate and normalize a folder path into OneDrive `sync_list` `/path/` format."""
    norm = normalize_remote_folder_path(raw_path)
    if norm == "/" or not norm.startswith("/"):
        return None, f"Cannot select root '/' directly as a selective folder rule: {raw_path!r}"
    if norm.startswith("!"):
        return None, f"Negative rules are not permitted in positive folder selection: {raw_path!r}"
    if ".." in norm.split("/"):
        return None, f"Path traversal ('..') is forbidden in folder rule: {raw_path!r}"
    if _UNSAFE_RULE_CHARS_RE.search(norm):
        return None, (
            f"Folder name contains unsupported wildcard or control characters: {raw_path!r}"
        )
    return f"{norm}/", ""


def plan_sync_rules(
    snapshot: DiscoverySnapshot | None,
    current_rules: tuple[str, ...] | list[str],
    selected_paths: set[str] | frozenset[str],
    expected_config_sha256: str | None = None,
    actual_config_sha256: str | None = None,
    now: datetime | None = None,
    max_inventory_age: timedelta = timedelta(hours=1),
) -> RulePlanResult:
    """Translate folder selections into safe `sync_list` rules and consequences."""
    errors: list[str] = []
    warnings: list[str] = []
    consequences: list[str] = []

    current_norm = sorted(
        {normalize_remote_folder_path(r) for r in current_rules if r.strip()}
    )
    selected_norm = sorted(
        {normalize_remote_folder_path(p) for p in selected_paths if p.strip()}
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

    if snapshot is None or not snapshot.is_complete or not snapshot.nodes:
        if set(selected_norm) != set(current_norm):
            errors.append(
                "Remote folder inventory is empty or unavailable; refusing to modify "
                "existing synchronization selections."
            )
        else:
            warnings.append("Remote folder inventory is unavailable or incomplete.")
    else:
        check_now = now if now is not None else datetime.now(timezone.utc)
        if snapshot.source_kind == "cached":
            warnings.append(
                "Showing cached folder inventory; refresh to verify current remote folders."
            )
        if check_now - snapshot.fetched_at > max_inventory_age:
            warnings.append(
                "Remote folder inventory may be stale; refresh before applying changes."
            )

    # Validate every selected path.
    validated_paths: list[str] = []
    for path in selected_norm:
        rule, err = validate_m2_folder_rule_path(path)
        if rule is None:
            errors.append(err)
        else:
            validated_paths.append(rule)

    if not validated_paths:
        errors.append(
            "At least one folder must remain selected; full-account or empty selection is blocked."
        )

    # Collapse redundant nested rules when an ancestor folder is already included.
    deduped_rules: list[str] = []
    for rule in sorted(set(validated_paths)):
        if any(rule.startswith(parent) for parent in deduped_rules):
            continue
        deduped_rules.append(rule)

    current_rule_set = {f"{p}/" for p in current_norm}
    proposed_set = set(deduped_rules)
    additions = tuple(sorted(proposed_set - current_rule_set))
    removals = tuple(sorted(current_rule_set - proposed_set))
    requires_resync = proposed_set != current_rule_set

    if additions:
        consequences.append(
            f"{len(additions)} folder(s) will be downloaded to your local sync folder."
        )
    if removals:
        consequences.append(
            f"{len(removals)} folder(s) will stop synchronizing. Remote cloud files will NOT "
            "be deleted, and existing local files are not automatically deleted."
        )
    if requires_resync:
        consequences.append(
            "OneDrive v2.5.12 requires a full --resync after changing sync_list rules."
        )
    consequences.append("Loose files in the sync root remain excluded (sync_root_files=false).")

    estimated_bytes: int | None = None
    if snapshot is not None and additions:
        size_by_rule = {
            f"{normalize_remote_folder_path(n.path)}/": n.size_bytes
            for n in snapshot.nodes
        }
        known_sizes = [size_by_rule.get(r) for r in additions]
        if all(isinstance(s, int) for s in known_sizes):
            estimated_bytes = sum(s for s in known_sizes if s is not None)

    return RulePlanResult(
        ok=len(errors) == 0,
        proposed_rules=tuple(deduped_rules),
        additions=additions,
        removals=removals,
        requires_resync=requires_resync,
        warnings=tuple(warnings),
        errors=tuple(errors),
        consequences=tuple(consequences),
        estimated_added_bytes=estimated_bytes,
    )
