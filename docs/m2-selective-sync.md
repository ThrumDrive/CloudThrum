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


## M2-C4: Interactive Microsoft Graph OAuth & Registration

### 1. Microsoft Entra Public-Client Application Registration

- **Entra tenant requirement:** A personal Microsoft account (`@outlook.com`, `@hotmail.com`, `@live.com`) can register an application in the Microsoft Entra admin center (free Microsoft Entra Free / Developer App Registration portal) without any paid Azure or Microsoft 365 subscription.
- **Supported account types:** Select **Personal Microsoft accounts only** (`consumers` authority: `https://login.microsoftonline.com/consumers/oauth2/v2.0/...`).
- **Platform & Redirect URI:** Add platform **Mobile and desktop applications**, with loopback redirect URI `http://127.0.0.1` (RFC 8252 §7.3 permits any ephemeral port on `127.0.0.1`, e.g. `http://127.0.0.1:<port>/callback`).
- **Public-client setting:** Set **Allow public client flows** = **Yes**; do **not** create or embed any client secret.
- **Minimum delegated Graph permissions:** `User.Read`, `Files.Read`, and `offline_access` (CloudThrum rejects responses missing `Files.Read`/`User.Read` or granting `*Write*`/`*.All` scopes).
- **Consent:** Interactive user consent in the system browser on first sign-in.
- **Distribution implications:** For eventual public releases, a publisher-owned public-client ID can be shipped with verified publisher metadata; during owner-supervised qualification, configure the ID without rebuilding CloudThrum via `CLOUDTHRUM_GRAPH_CLIENT_ID` or `<state_dir>/graph-client-id.txt`.

### 2. Googlebook Apps Lab Browser & Loopback Boundary

- `LoopbackOAuthListener` binds exclusively to `127.0.0.1` on an ephemeral port (`port=0`) before opening the system browser (`QDesktopServices.openUrl`), validates the `/callback` path and `state` parameter, rejects duplicate/unsolicited/expired/malformed callbacks, enforces a bounded lifetime (`180s`), and returns a minimal HTML confirmation page containing no credentials.
- If the browser runs inside the same Linux VM / Apps Lab environment as CloudThrum, `127.0.0.1:<port>` is directly reachable. If a future host configuration isolates the browser outside the VM's loopback namespace, a supported OAuth 2.0 Device Authorization Grant (`urn:ietf:params:oauth:grant-type:device_code`) would be required as an alternative.

### 3. Synchronization-Profile Identity Distinction

- `abraunegg/onedrive` v2.5.12 does not expose a documented, non-secret, machine-readable drive ID in `config` or `sync_list`, and CloudThrum never extracts or reuses the backend's own OAuth tokens.
- `cloudthrum.core.profile_identity.ProfileIdentityStatus` distinguishes `UNBOUND` (Graph-authenticated account/drive verified independently, backend drive ID not yet independently established), `OWNER_CONFIRMED` (never treated as technical proof), `GRAPH_VERIFIED`, and `BACKEND_VERIFIED`.
- Read-only remote folder discovery is permitted in the `UNBOUND` state; operational `Apply` remains disabled until independent backend identity binding and resync recovery are qualified.

### 4. Shared Exclusion, Pre-Replacement Validation, and Persistent Recovery

- `MonitorController._acquire_op_lock_or_fail()` acquires `cloudthrum-profile-op.lock` **before** checking `tx-state.json`, and `finish_async_preflight()` revalidates `tx-state.json` and preflight checks immediately before launching the backend. Note: `cloudthrum-profile-op.lock` coordinates cooperating CloudThrum operations; an independently launched external `onedrive` process is detected via `ProcessInspector` rather than prevented by the advisory lock alone.
- `TransactionalConfigManager.apply_plan()` validates proposed rules in an isolated temporary directory **before** replacing `sync_list`, and revalidates configuration digests and competing processes immediately before replacement.
- Interruption during `index_rebuild_in_progress` or `backend_outcome_uncertain` transitions on recovery to `config_restored_verification_pending` rather than deleting `tx-state.json`, keeping monitoring blocked until `resolve_verified_recovery()` records explicit verification evidence.

## C5 Owner-Supervised Read-Only Physical Qualification Procedure

1. **Register public-client app (one-time):** Register a personal-account public-client app in Microsoft Entra as documented above (`http://127.0.0.1`, `Files.Read` + `User.Read` + `offline_access`, no client secret).
2. **Verify frozen candidate:** Extract or check out the exact frozen M2-C4 commit, verify `python3 -m compileall -q src tests scripts`, portable tests, and `sha256sum -c qualification/g1-g2/SHA256SUMS`.
3. **Launch temporary read-only candidate (no persistent install):** Export `CLOUDTHRUM_GRAPH_CLIENT_ID=<app-id>` and launch CloudThrum directly from the verified checkout/extraction (`PYTHONPATH=src python3 -m cloudthrum`) without installing a new desktop entry. (Stopping the active monitor is **not** required for read-only discovery, because no `sync_list`, `config`, or OneDrive SQLite database mutation occurs.)
4. **Open Manage folders & authorize:** Click **Manage synchronized folders**, verify existing `sync_list` rules are already inspectable before sign-in, click **Connect Microsoft account**, and complete browser sign-in.
5. **Verify callback & identity display:** Confirm the browser displays the clean confirmation page, CloudThrum closes the loopback listener, and the dialog displays the verified account, drive ID, and `Unbound (read-only discovery only)` binding status.
6. **Compare hierarchy:** Expand the discovered folder tree and compare top-level and nested folders (including spaces/Unicode) against the OneDrive web interface.
7. **Test refresh & cancellation:** Click **Refresh** and test **Cancel** during discovery; verify UI remains responsive and dialog closes cleanly.
8. **Disconnect & verify cleanup:** Click **Disconnect**, confirm `graph-token.json` is removed from the state directory, and verify `sync_list`, `config`, and synchronized files are completely unchanged.
