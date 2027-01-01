# CloudThrum M2 — Graphical Selective Synchronization Architecture (M2-C2)

## 1. Remote Discovery Architecture Decision

Direct inspection of `abraunegg/onedrive` `v2.5.12` (`src/main.d#L605`) confirms it provides no read-only remote folder-tree enumeration CLI command.

**Recommended mechanism**: Read-only Microsoft Graph delegated API (`PaginatedGraphDiscoveryAdapter` in `src/cloudthrum/core/discovery.py`) over `https://graph.microsoft.com/v1.0/me/drive/...`:
- **Minimum required scope**: `Files.Read` (plus `User.Read` / `offline_access` for account binding and refresh), **strictly separate** from `abraunegg/onedrive`'s own token store (CloudThrum never reads or repurposes `onedrive`'s `refresh_token`).
- **Account & drive binding**: `DiscoverySnapshot` records `account_id` and `drive_id`; `plan_sync_rules()` rejects mismatches against the active profile.
- **Security**: `validate_graph_url()` enforces `https://graph.microsoft.com/v1.0/...` on all `@odata.nextLink` pagination URLs, preventing credential forwarding to untrusted hosts, and detects pagination cycles, duplicate folder IDs/paths, and oversized traversals.
- **Remaining owner authorization**: Delegated Microsoft Graph OAuth consent (`Files.Read`) is not yet wired and remains disabled in M2-C2.

## 2. Backend `sync_list`, `--dry-run`, and `--resync` Findings (`v2.5.12`)

- **Empty `sync_list` hazard** (`src/clientSideFiltering.d#L190-L202`): If `sync_list` contains no rules, `onedrive` disables selective filtering and synchronizes the **entire account**. `plan_sync_rules()` therefore blocks empty selections and distinguishes stopping synchronization from selecting zero folders.
- **Partial parent exclusions**: Deselecting a child of an already-selected parent cannot be safely represented via positive-only rules without omitting loose files directly in the parent; `FolderSelectionModel` blocks this and explains how to deselect the parent and select specific subfolders instead.
- **`--dry-run` vs `--resync` database effects** (`src/main.d#L745-L851`): `--dry-run` operates on an isolated dry-run database copy (`items-dryrun.sqlite3`) and cleans it up on exit, whereas an actual `--resync` rebuilds the live `items.sqlite3` database. Restoring `sync_list` configuration bytes does **not** roll back a completed or interrupted `--resync` database rebuild.

## 3. Transactional Configuration & UI Workflow

- `TransactionalConfigManager` (`src/cloudthrum/core/config_tx.py`) acquires a dedicated `InstanceLock` (`cloudthrum-tx.lock`), checks `ProcessInspector`, writes persistent `tx-state.json` (`0o600`), creates a `0o600` backup, runs `os.fsync` + `os.replace`, supports `recover_interrupted_transaction()`, and keeps `operational_mutations_enabled=False` by default.
- `SelectiveSyncDialog` (`src/cloudthrum/qt/selective_sync_dialog.py`) runs asynchronous discovery with progress, cancellation, late-result fencing, human-readable storage sizes, and plain-language consequence previews.
