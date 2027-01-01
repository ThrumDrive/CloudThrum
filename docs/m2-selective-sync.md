# CloudThrum M2 — Graphical Selective Synchronization Architecture

## 1. Verified `abraunegg/onedrive` `v2.5.12` Capability Findings

Direct inspection of `abraunegg/onedrive` `v2.5.12` source and documentation establishes:

1. **No read-only remote folder-tree CLI**: `onedrive` (`src/main.d#L605`) provides `--display-sync-status`, `--display-config`, `--get-sharepoint-drive-id`, and `--dry-run`, but has **no** command that enumerates the user's personal remote folder hierarchy without running synchronization or touching the local SQLite database.
2. **`sync_list` & `--resync` semantics** (`src/main.d#L817-L851`, `docs/usage.md#L1104`):
   - Any modification to `sync_list` requires `--resync`; without `--resync`, `onedrive` exits with `"An application configuration change has been detected where a --resync is required"`.
   - Deselecting a folder from `sync_list` stops future synchronization for that folder; it does **not** delete remote cloud files and does **not** automatically delete existing local copies (which become unmonitored after `--resync`).
3. **Recommended Discovery Boundary**: `PaginatedGraphDiscoveryAdapter` (`src/cloudthrum/core/discovery.py`) defines a read-only Microsoft Graph `/v1.0/me/drive/...` paginated folder-enumeration contract (`@odata.nextLink`), injectable for synthetic tests and isolated from operational OAuth credentials until independent approval.

## 2. M2 Workflow & Safety Architecture

`Discover → Select → Review → Validate → Confirm → Apply → Verify`

- **`discovery.py`**: `RemoteFolderNode`, `DiscoverySnapshot`, `PaginatedGraphDiscoveryAdapter` (pagination, Unicode/spaces, nested paths, cancellation, error handling, no credential logging), `FixtureDiscoveryProvider`.
- **`selection.py`**: `FolderSelectionModel` (hierarchical selection, parent-child consistency, search/filter, discard, refresh preserving valid pending selections, local-availability vs selected distinction, empty/incomplete inventory safety).
- **`rule_planner.py`**: `plan_sync_rules()` (pure rule normalization, nested-rule deduplication, unsafe character/traversal rejection, external config hash check, `--resync` requirement, consequence explanation).
- **`config_tx.py`**: `TransactionalConfigManager` (operational mutations **disabled by default** in M2; blocks concurrent modification while monitor is running; creates `0o600` backup, dry-run hook, `os.fsync` + `os.replace`, automatic backup restoration on failure).
- **`selective_sync_dialog.py`**: Warm-neutral `SelectiveSyncDialog` accessible from `CloudThrumWindow` (`"Manage folders..."`), with Apply disabled until operational discovery and `--resync` recovery are independently qualified.
