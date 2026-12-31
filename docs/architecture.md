# CloudThrum Architecture (G3-A-R1)

## 1. Overview

CloudThrum is a native graphical cloud synchronization manager for Googlebooks and desktop Linux, initially wrapping the `abraunegg/onedrive` `2.5.12` CLI client in `--monitor` mode.

The G3-A increment replaces the single-file G1–G2 prototype (`qualification/g1-g2/manager.py`, preserved byte-for-byte) with a modular Python 3.13 / PyQt6 architecture that cleanly separates portable domain logic from Qt/Wayland UI and `QProcess` integration.

## 2. Package Layout

```text
src/cloudthrum/
├── __init__.py              # Package metadata (import-safe)
├── app.py                   # Import-safe application entry point & lock guard
├── core/
│   ├── __init__.py
│   ├── controller.py        # MonitorController & BackendProcess protocol
│   ├── decoding.py          # Bounded IncrementalLineDecoder & DecodedRecord
│   ├── history.py           # Bounded UI/diagnostic line history
│   ├── locking.py           # Hardened per-user advisory flock instance lock
│   ├── logging_utils.py     # Hardened bounded private rotating file logger
│   ├── process_check.py     # Conservative competing-process inspection
│   ├── profile.py           # Read-only fail-closed selective-profile preflight
│   └── state.py             # Anchored OneDrive 2.5.12 SyncStateMachine
└── qt/
    ├── __init__.py
    ├── main_window.py       # CloudThrumWindow (off-thread preflight, async close)
    ├── process_adapter.py   # QtBackendProcess wrapping QProcess
    └── theme.py             # Warm-neutral stylesheet (no blue accents)
```

## 3. Core Design Boundaries

### 3.1 Read-Only Selective-Profile Preflight (`cloudthrum.core.profile`)

- `ProfileConfig` explicitly models `name`, `display_name`, `config_dir`, `sync_dir`, `state_dir`, `lock_file`, `log_file`, and `backend_executable`.
- G3-A defaults exclusively to the existing personal profile (`~/.config/onedrive-personal`, `~/OneDrive-Personal`, `~/.local/state/onedrive-personal`).
- **Fail-closed selective preflight** (distinct from future M2 graphical selection editing):
  - Read-only validation of regular non-symlink `config` and `sync_list` files.
  - Verifies `sync_dir` matches the expected profile root, rejects duplicate/malformed config keys, and blocks unsafe options (`resync`, `upload_only`, `download_only`, `local_first`, `force_sync`).
  - Verifies non-empty `sync_list` with at least one positive inclusion rule and explicit root-file exclusion (`sync_root_files = "false"` in `config` or `!*` / `!/*` / `!/` in `sync_list`, per OneDrive 2.5.12 semantics).
  - Never reads token contents (`refresh_token`, etc.), never edits configuration files, and never accesses school accounts.

### 3.2 Single-Instance & Competing Process Protection (`locking.py`, `process_check.py`)

- **Advisory lock**: `InstanceLock` acquires a private per-user `fcntl.flock(LOCK_EX | LOCK_NB)` lock inside a `0o700` state directory (`0o600` regular lock file), rejecting symlinks, non-regular files, and unsafe UID ownership, and closing descriptors on every failure path.
- **Limitation**: External `onedrive` invocations or third-party tools that do not honor CloudThrum's advisory lock can still race; this lock does not claim universal exclusion.
- **Non-blocking process inspection**: `CloudThrumWindow` executes preflight (`PgrepProcessInspector`) off the GUI thread with generation-based cancellation/stale-result fencing and a final competing-process check before launching `QProcess`. CloudThrum **never** kills competing processes.

### 3.3 Anchored Subprocess Output & State Machine (`controller.py`, `state.py`)

- `QtBackendProcess` invokes `QProcess` with explicit `argv` (`["--confdir=<path>", "--monitor"]`) and no shell.
- `SyncStateMachine` uses **anchored** OneDrive `2.5.12` line patterns and distinguishes:
  - `STOPPED`, `STARTING`, `BACKEND_RUNNING`, `MONITORING_INITIALIZED`, `INITIAL_RECONCILIATION`, `RECONCILING` (subsequent sync activity), `SYNCED` (updates `last_successful_sync_at` and clears stale `last_error`), `DEGRADED`, `STOPPING`, and `FAILED`.
- Unknown, negative, or truncated output **never** establishes `SYNCED`. Process running (`BACKEND_RUNNING`) is never equated with cloud consistency (`SYNCED`).
- `MonitorController` notifies observers whenever any `StateSnapshot` field changes.
- Unexpected exits (including exit code `0` when stop was not requested) and crashes transition to `FAILED` with explicit `ExitKind` (`NORMAL`, `CRASH`, `UNEXPECTED`), with no automatic restart.

### 3.4 Bounded Decoding, History & Hardened Logging (`decoding.py`, `logging_utils.py`)

- `IncrementalLineDecoder` uses `codecs.getincrementaldecoder("utf-8")(errors="replace")` and emits `DecodedRecord(text, truncated)` bounded to `max_line_bytes` for both oversized complete and partial lines. Truncated records are ineligible for status interpretation.
- `PrivateRotatingLogger` enforces non-symlink `0o700` directories and `0o600` regular files owned by the current UID, sanitizes control characters and obvious token patterns, bounds rotated files, and surfaces handler write/rotation errors truthfully via `handleError` without crashing or blocking shutdown.

### 3.5 Lifecycle & Asynchronous Shutdown (`main_window.py`, `app.py`)

- `CloudThrumWindow` cancels any pending autostart `QTimer` before accepting close, fences callbacks after close (`_closed`), retains `InstanceLock` until the owned process has fully stopped and the window/application exits, and performs asynchronous `terminate()` without GUI blocking waits or automatic `kill()`.
