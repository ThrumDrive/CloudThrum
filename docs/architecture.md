# CloudThrum Architecture (G3-A-R2)

## 1. Overview

CloudThrum is a native graphical cloud synchronization manager for Googlebooks and desktop Linux, initially wrapping the `abraunegg/onedrive` `2.5.12` CLI client in `--monitor` mode.

The G3-A increment replaces the single-file G1–G2 prototype (`qualification/g1-g2/manager.py`, preserved byte-for-byte) with a modular Python 3.13 / PyQt6 architecture that cleanly separates portable domain logic from Qt/Wayland UI and `QProcess` integration.

## 2. Core Design & Enforcement Boundaries

### 2.1 Narrow Selective-Profile Preflight (`cloudthrum.core.profile`)

- `ProfileConfig` explicitly models `name`, `display_name`, `config_dir`, `sync_dir`, `state_dir`, `lock_file`, `log_file`, and `backend_executable`.
- G3-A defaults exclusively to the existing personal profile (`~/.config/onedrive-personal`, `~/OneDrive-Personal`, `~/.local/state/onedrive-personal`).
- **Fail-closed narrow literal-folder preflight** (distinct from future M2 graphical selection editing):
  - `os.lstat()` checks regular-file, non-symlink, and size bounds *before* opening `config` or `sync_list` (preventing blocking opens on FIFOs/devices), followed by `O_NOFOLLOW | O_NONBLOCK` and `os.fstat()` re-verification.
  - `config` is parsed against an explicit allowlist of safe OneDrive `2.5.12` keys (`sync_dir`, `sync_root_files`, `skip_dotfiles`, `skip_symlinks`, `monitor_interval`, `rate_limit`, `threads`, `no_remote_delete`, `use_recycle_bin`), rejecting unknown/unsafe keys (`resync`, `upload_only`, `download_only`, `local_first`, `force_sync`, etc.), duplicate keys, and unsupported values (`sync_root_files` or `no_remote_delete` set to anything other than `"false"`).
  - `sync_list` is restricted to narrow literal folder inclusion rules (e.g. `/Googlebook-Sync-Test/`), rejecting wildcards (`*`, `?`, `[`, `]`), `..`, bare `/`, and unsupported negative rules. Per upstream `abraunegg/onedrive` `v2.5.12` (`src/config.d` line 442: `boolValues["sync_root_files"] = false;`, and `docs/usage.md` lines 1426–1430), `sync_list` acts as an allow-list and `sync_root_files` defaults to `false`, excluding loose sync-root files without requiring a negative `!/*` rule (and `sync_root_files = "true"` is blocked).
  - **Race limitation**: Config validation is read-only before launch; CloudThrum cannot atomically lock OneDrive's configuration files against external edits occurring after preflight.
  - Never reads token contents (`refresh_token`, etc.), never edits configuration files, and never accesses school accounts.

### 2.2 Single-Instance & Off-Thread Process Inspection (`locking.py`, `process_check.py`, `main_window.py`)

- **Advisory lock**: `InstanceLock` acquires a private per-user `fcntl.flock(LOCK_EX | LOCK_NB)` lock inside a `0o700` state directory (`0o600` regular lock file), using complementary pathname (`lstat`) and descriptor (`fstat`) validation (`S_ISREG`, `st_nlink == 1`, `st_uid == getuid()`, matching `(st_dev, st_ino)`), enforcing `os.fchmod(fd, 0o600)`, and closing descriptors on all failure paths.
- **Residual same-UID race**: User-space `lstat`+`open`+`fstat`+`lstat` validation narrows TOCTOU and detects post-open pathname replacement, but cannot provide atomic exclusion against concurrent same-UID mutations after validation.
- **Off-thread preflight**: `CloudThrumWindow` runs `PgrepProcessInspector` off the GUI thread with generation-based cancellation/stale-result fencing and exception handling. No synchronous `pgrep` runs on the GUI thread.
- **Unavoidable external-client race**: External `onedrive` invocations or tools that do not honor CloudThrum's advisory lock can still race between preflight completion and backend launch; CloudThrum does not claim universal exclusion and never kills competing processes.

### 2.3 Anchored Subprocess Output & State Machine (`controller.py`, `state.py`)

- `QtBackendProcess` invokes `QProcess` with explicit `argv` (`["--confdir=<path>", "--monitor"]`) and no shell.
- `SyncStateMachine` uses anchored OneDrive `2.5.12` patterns (including `Sync with Microsoft OneDrive is complete`) and distinguishes `STOPPED`, `STARTING`, `BACKEND_RUNNING`, `MONITORING_INITIALIZED`, `INITIAL_RECONCILIATION`, `RECONCILING`, `SYNCED`, `DEGRADED`, `STOPPING`, and `FAILED`.
- Unknown, negative, or truncated output never establishes `SYNCED`. Process running (`BACKEND_RUNNING`) is never equated with cloud consistency (`SYNCED`).
- `MonitorController` notifies observers whenever any `StateSnapshot` field changes.

### 2.4 UTF-8 Byte-Budgeted Decoding & Redacted Private Logging (`decoding.py`, `logging_utils.py`)

- `IncrementalLineDecoder` enforces `max_line_bytes` on actual UTF-8 byte length (including `\ufffd` replacement bytes) in linear time, marking oversized complete and partial lines `truncated=True` (ineligible for status interpretation).
- `MonitorController._emit_line()` sanitizes records via `sanitize_log_line()` **before** any sink (history buffer, UI, or rotating file logger), redacting credential values (`key=value`, JSON fields, `Bearer`/`Basic` tokens) and suppressing PEM/JWT-like records. This redaction is best-effort and not claimed exhaustive against arbitrary unknown formats.
- `PrivateRotatingLogger` rejects symlinks, hardlinks, non-regular files, and unsafe UID ownership, enforces `os.fchmod(fd, 0o600)`, bounds rotated files, and surfaces `emit`/rotation errors truthfully.

### 2.5 Responsive Layout, Branding & Controllable Quit (`main_window.py`, `app.py`)

- `CloudThrumWindow` wraps its layout in a `QScrollArea` with `QSizePolicy.Minimum` on essential labels/status/buttons/footer and a minimum readable height on `QPlainTextEdit`, preventing vertical collapse on restored or constrained windows without forcing maximization or hardcoding device screen dimensions.
- `configure_application_metadata()` sets CloudThrum-owned Qt metadata (`applicationName`, `applicationDisplayName`, `organizationName`, `desktopFileName="cloudthrum"`) and explicit `CloudThrum` dialog titles; host window decoration fallback remains controlled by the desktop compositor.
- `app.setQuitOnLastWindowClosed(False)` keeps the Qt event loop alive while `CloudThrumWindow` coordinates asynchronous shutdown (`request_quit()` / `closeEvent()`).
- Pending autostart `QTimer` is cancelled before accepted close, post-close UI callbacks are guarded (`_closed`), and `InstanceLock` is retained until the owned process has stopped and the window/application exits.
- Uncontrollable host/OS termination (e.g. `SIGKILL` or desktop session force-kill) cannot be deferred by any user-space Qt application. No automatic forced `kill()` is issued.
