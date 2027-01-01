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


## M2-C4 / C5-A: Interactive Microsoft Graph OAuth & Registration

### 1. Microsoft Entra Public-Client Application Registration

Official references:
- [Redirect URI (reply URL) restrictions and best practices](https://learn.microsoft.com/en-us/entra/identity-platform/reply-url)
- [Register an application with the Microsoft identity platform](https://learn.microsoft.com/en-us/graph/auth-register-app-v2)

Exact requirements:
- **Registration tenant eligibility:** A pure personal Microsoft account (`@outlook.com`, `@hotmail.com`, `@live.com`) without a directory tenant signs into the shared *Microsoft Services Tenant*, which cannot create standard App Registrations. You must register inside a **Microsoft Entra ID Free** directory tenant (obtained via a free Azure account or Microsoft Entra sign-up; no paid Azure or Microsoft 365 subscription is required to retain an Entra ID Free tenant for app registration).
- **Supported account types:** Select **Personal Microsoft accounts only** (`signInAudience: "PersonalMicrosoftAccount"`, consumers authority `https://login.microsoftonline.com/consumers/oauth2/v2.0/...`).
- **Platform & Redirect URI contract:** Under **Authentication → Add a platform → Mobile and desktop applications**, register the exact custom redirect URI:
  `http://127.0.0.1/callback`
  Per Microsoft's reply-URL documentation, Microsoft Entra ignores the ephemeral port on loopback URIs (`http://127.0.0.1:<port>/callback`) **while enforcing exact path matching**, and recommends `http://127.0.0.1` over `http://localhost` to avoid local firewall or `/etc/hosts` interference.
- **Public-client setting & manifest:** Set **Allow public client flows** = **Yes** (`"isFallbackPublicClient": true` in the app manifest). Do **not** create or embed any client secret.
- **Minimum delegated Graph permissions:** Under **API permissions → Microsoft Graph → Delegated permissions**, add `User.Read`, `Files.Read`, and `offline_access`. CloudThrum rejects token responses missing `User.Read` or `Files.Read`, or granting `*Write*` / `*.All` scopes.
- **Consent:** Interactive user consent in the system browser on first sign-in.
- **Client ID configuration:** Supply the Application (client) ID without modifying or rebuilding CloudThrum via `CLOUDTHRUM_GRAPH_CLIENT_ID` or `<state_dir>/graph-client-id.txt`.

### 2. Executable Behavior & Storage Contract

- **Credential store file:** `graph-discovery-auth.json` inside `<state_dir>` (with `0o700` directory and `0o600` file permissions, `lstat`/`fstat` verification, `O_NOFOLLOW | O_NONBLOCK`, bounded reads, and strict schema/scope/timezone-aware-expiry validation).
- **Main-window entry button:** **Manage folders...**
- **Folder-dialog controls:** **Connect Microsoft account**, **Cancel sign-in**, **Disconnect**, **Refresh**, **Cancel**, **Discard changes**, **Apply changes** (disabled), **Close**.
- **Isolated read-only launch:** `PYTHONPATH=src python3 -m cloudthrum --read-only-qualification` opens `SelectiveSyncDialog` directly against a private temporary `state_dir` (`cloudthrum-c5-qual-*`, deleted on exit) and reads existing `sync_list` rules read-only without starting `MonitorController`, acquiring the operational profile lock, touching OneDrive's SQLite database, or stopping an already-running CloudThrum monitor.
- **Operational recovery restriction:** Both `apply_plan()`, `recover_interrupted_transaction()` (when `operational_mutations_enabled=False`), and `resolve_verified_recovery()` remain disabled until independent backend identity binding and resync verification are qualified.
- **Local disconnect vs. consent revocation:** Clicking **Disconnect** deletes local `graph-discovery-auth.json` credentials and clears discovered account/folder state in the UI. To revoke previously granted consent server-side, visit `https://account.live.com/consent/Manage`.

## C5 Owner-Supervised Read-Only Physical Qualification Sequence

> **Privacy rule:** Do not post personal folder names, account identifiers, access tokens, refresh tokens, or authorization codes in GitHub comments or screenshots.

### C5-B — Credential-free browser and loopback probe (run first)

From the verified checkout or archive extraction:
```bash
PYTHONPATH=src python3 -m cloudthrum --loopback-probe
```
- Binds exclusively to `127.0.0.1` on an ephemeral port, opens a benign local confirmation URL in the system browser via Qt, transmits no credentials, and requires no Microsoft account or app registration.
- Expected output: `LOOPBACK PROBE: PASS (browser reached 127.0.0.1 loopback listener)`.
- If it reports `HOLD`, stop here; do not weaken loopback restrictions (device authorization flow would be evaluated as a follow-up).

### C5-C — Owner Microsoft Entra application registration (one-time)

1. Sign in to the Microsoft Entra admin center inside a **Microsoft Entra ID Free** directory tenant.
2. Go to **App registrations → New registration**:
   - Name: `CloudThrum Personal Read-Only`
   - Supported account types: **Personal Microsoft accounts only**
   - Redirect URI: **Public client/native (mobile & desktop)** → `http://127.0.0.1/callback`
3. Under **Authentication → Advanced settings**, set **Allow public client flows** to **Yes** and save.
4. Under **API permissions → Add a permission → Microsoft Graph → Delegated permissions**, add `User.Read`, `Files.Read`, and `offline_access`.
5. Copy the **Application (client) ID**.

### C5-D — Actual personal-account read-only authentication and folder discovery

1. Launch the isolated read-only qualification dialog (no persistent installation; your active CloudThrum monitor may remain running):
   ```bash
   CLOUDTHRUM_GRAPH_CLIENT_ID="<your-client-id>" PYTHONPATH=src python3 -m cloudthrum --read-only-qualification
   ```
2. Verify existing `sync_list` rules appear in **Review & consequences preview** before signing in, and **Apply changes** is disabled.
3. Click **Connect Microsoft account** and complete sign-in and read-only consent in the browser.
4. Confirm the browser displays the credential-free confirmation page, CloudThrum shows your verified account, drive ID, and `Unbound` status, and **Apply changes** remains disabled.
5. Inspect top-level and nested folders, test **Filter folders...**, compare representative folders against OneDrive web, and preview tentative checkbox selections.

### C5-E — Refresh, cancellation, disconnect, and integrity reconciliation

1. Click **Refresh** and test **Cancel** during discovery; confirm the UI remains responsive.
2. Click **Disconnect** and confirm the dialog returns to `Not connected`, clears the discovered tree, and retains existing `sync_list` rules in the preview.
3. Click **Close** (temporary `cloudthrum-c5-qual-*` directory is removed automatically).
4. Verify `~/.config/onedrive/sync_list`, `~/.config/onedrive/config`, and synchronized files are completely unchanged.
