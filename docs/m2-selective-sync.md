# CloudThrum M2 — Architecture, Auth & End-to-End Workflow (M2-C3)

## 1. Microsoft Graph Public-Client Authentication (`core/graph_auth.py`)

- **Flow**: OAuth 2.0 Authorization Code with PKCE (`S256`) against `https://login.microsoftonline.com/consumers/oauth2/v2.0/...`.
- **Zero embedded secrets**: Uses a public-client registration (`client_id` only); no client secrets are embedded, and no Azure paid services are required.
- **Minimum read-only scopes**: `Files.Read User.Read offline_access`.
- **Token isolation**: `PrivateTokenStore` stores tokens in `~/.local/state/onedrive-personal/graph-discovery-auth.json` (`0o600`, non-symlink, non-hardlink), **never** reading or reusing `abraunegg/onedrive`'s token files.
- **Owner app registration prerequisites**: Register a free Microsoft Entra / personal-account public client app (supported account types: *Personal Microsoft accounts only*, redirect URI: `http://localhost:8765/callback` as Mobile & desktop application, delegated permissions: `Files.Read`, `User.Read`).

## 2. Verified Account & Drive Binding

- `GraphAuthManager.verify_authenticated_identity()` queries `GET https://graph.microsoft.com/v1.0/me` and `GET https://graph.microsoft.com/v1.0/me/drive` so `account_id`, `user_principal_name`, and `drive_id` come exclusively from authenticated Graph responses.
- `reconcile_graph_identity_with_profile()` rejects account/drive mismatches and missing profile bindings.
- **Limitation**: `abraunegg/onedrive` `v2.5.12` does not expose `account_id`/`drive_id` through a non-syncing CLI flag without `--display-sync-status`; operational Apply remains disabled until profile identity binding is independently established.

## 3. Production-Oriented Discovery Transport (`core/discovery.py`)

- `UrllibGraphTransport` enforces `https://graph.microsoft.com/v1.0/...`, blocks all HTTP redirects (preventing `Authorization` header forwarding), enforces `4 MiB` response bounds, `15s` request timeouts, `60s` traversal deadlines, and bounded `429`/`503` retries respecting cancellation.
- Exact folder names and IDs are preserved without `.strip()`. Missing `childCount` or malformed entries fail closed rather than silently producing an incomplete inventory.

## 4. Shared Exclusion, Persistent Transactions & E2E Workflow (`controller.py`, `config_tx.py`, `workflow.py`)

- `MonitorController` and `TransactionalConfigManager` share `state_dir / "cloudthrum-profile-op.lock"` (`InstanceLock`) and require `ProcessInspector`.
- `MonitorController` blocks monitor startup if `tx-state.json` exists.
- `TransactionalConfigManager.recover_interrupted_transaction()` enforces the same shared lock, `ProcessInspector`, `O_NOFOLLOW`/regular/ownership checks, independently derived `state_dir / f"sync_list.bak.{tx_id}"`, and refuses to overwrite externally modified `sync_list`.
- `SelectiveSyncWorkflowCoordinator` exercises `Discover → Select → Review → Confirm → Stop monitor → Acquire exclusion → Validate (isolated temp dir) → Back up → Apply → Rebuild index → Verify → Resume monitoring` on synthetic backends, never auto-retrying ambiguous `--resync` outcomes or auto-resuming monitoring after unresolved transactions.
