# M2-C5-F1: Provider-Neutral Discovery, Draft Upstream Proposals & Backend Qualification

> **Status:** Draft specifications for independent review. **Do not publish upstream** and **do not upgrade the installed `onedrive` v2.5.12 backend** during C5-F1.

## 1. Existing Backend Identity Blocker (`abraunegg/onedrive` v2.5.12)

Pinned upstream source: `abbb800775e61508fb6283dfd87cf81d8c2b1f37` (`v2.5.12`).

- `onedrive` v2.5.12 does not expose a documented, machine-readable, non-secret authenticated identity interface.
- Log parsing and credential-adjacent diagnostics are explicitly rejected as unstable and unsafe.
- `AbrauneggDiagnosticSnapshot` models non-secret drive/root/type fields strictly as `EvidenceProvenance.CACHED` / `UNAVAILABLE`, never `AUTHENTICATED`.
- Consequently, no actual provider currently supplies the independently attested resource binding required for operational `Apply`.

## 2. Draft Upstream Proposals (Not Published Upstream)

### 2A. Primary Proposal — Minimal Authenticated Identity Command

- **Conceptual invocation:** `onedrive --confdir <directory> --display-identity-json`
- **Versioned JSON schema (`schemaVersion: "1.0"`):**
  ```json
  {
    "schemaVersion": "1.0",
    "status": "authenticated",
    "cloudEnvironment": "global",
    "driveType": "personal",
    "effectiveDriveId": "<opaque-drive-id>",
    "effectiveRootItemId": "<opaque-root-item-id>",
    "observedAt": "2027-01-01T00:00:00Z",
    "backendVersion": "2.5.x"
  }
  ```
- **Required semantics:**
  - Uses backend-owned authentication and refreshes tokens per configured profile.
  - Emits **zero** credentials, tokens, or authorization headers.
  - Performs **no** file transfers, **no** live reconciliation SQLite DB access, **no** `sync_list` modification, and **no** monitor startup.
  - Respects configured `drive_id` / `config` overrides (`effectiveDriveId` / `effectiveRootItemId`).
  - Returns explicit structured `error` / `unavailable` states when unauthenticated or offline.
  - **Concurrency caveat:** Concurrent safety with an active `--monitor` process must **not** be claimed until token-refresh and profile-state locking interactions are independently verified upstream.

### 2B. Secondary Proposal — Lazy Single-Parent Browsing

- **Distinction from previously rejected exhaustive traversal:** Earlier upstream requests for full recursive remote traversal were rejected due to API/rate-limit cost. A **lazy single-parent** command (`--list-remote-children-json --parent-id <id> --page-token <tok>`) fetches only one parent page on demand, eliminating recursive Graph walks and credential-borrowing workarounds.

## 3. Isolated `rclone` Discovery Policy (`v1.76.1`, `90b51bb9bccc1df9ab0edb9524b30345315ab00b`)

### Contract Status Distinction
- **Implemented synthetic contracts:** `identity_evidence.py` (`VerifiedBindingContext`, `TrustModel`, `evaluate_resource_and_profile_binding`), `discovery_contracts.py` (`parse_validated_lazy_listing`, `classify_discovery_evidence`, `build_manual_fallback_listing`, `graph_snapshot_to_lazy_listing`), and `provider_adapters.py` (`RcloneInvocationPolicy`, `RcloneInvocationSpec`, `build_rclone_lsjson_argv`, `parse_rclone_lsjson_payload`, `AbrauneggDiagnosticSnapshot`).
- **Unverified real-provider behavior:** Actual `rclone v1.76.1` runtime `lsjson` output, real Microsoft OAuth token grants under `rclone`, and real `onedrive` identity attestation have **not** been executed or verified against live accounts.
- **Proposed upstream interfaces:** Section 2 (`--display-identity-json` and lazy single-parent browsing).
- **Remaining operational blockers:** No actual provider currently supplies independently attested resource binding + organizational policy compliance, and the backend safety qualification track (Section 4) remains pending.

### Mandatory Policy Safeguards
- **Proposed reduced scope set:** `Files.Read offline_access` (subject to actual provider grant verification).
- **Enforced in `RcloneInvocationPolicy` / `build_rclone_lsjson_argv` / `validate_rclone_scopes`:**
  - `disable_site_permission = false` and exact requested-scope allowlist (`Files.Read`, `offline_access`).
  - Exact effective-grant allowlist rejecting any unexpected or broad cached grants (`*ReadWrite*`, `*.All`, `Sites.*`, etc.) and unknown/missing grants even in preview-only mode.
  - Forbid SharePoint-host `.default` token derivation, client-credentials flow, alternate resource-token acquisition, and environment-based policy overrides.
  - Construct exact fixed `rclone lsjson --config <protected> --dirs-only --max-depth 1 <remote>:<path>` argument vector from typed inputs; reject unapproved executables, remotes, config paths, option injection, and shell metacharacters.
  - `parse_rclone_lsjson_payload()` validates only actual `rclone lsjson` fields (`Path`, `Name`, `Size`, `MimeType`, `ModTime`, `IsDir`, `ID`), marks entries `CACHED` (never promoting caller-provided drive IDs to `AUTHENTICATED`), and returns `PARTIAL` status.

## 4. Separate Backend Safety Qualification Track

Before expanding `sync_list` scope or enabling organizational/Business deployment, a successor backend build must pass a dedicated qualification gate covering:

- **Upstream issues:** `abraunegg/onedrive` `#3935`, `#4001`, `#4013`, `#3961` and PR `#3999`. (Do **not** assume `v2.5.13` includes every fix until exact commits are verified.)
- **Qualification controls:** Exact release/commit pinning; independent backups; disposable migration rehearsal; move-outside-selected-scope reconciliation; stale excluded-folder bindings; interrupted startup/reconciliation; protective exit with no blind auto-restart; conflict preservation; offline edits and resumption; independent local/remote manifests; personal transfer regressions; **Microsoft's April 1, 2027 Business/SharePoint transfer-authentication change**; and native Googlebook qualification.
