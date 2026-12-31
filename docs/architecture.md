# CloudThrum Architecture (G3-A)

## 1. Overview

CloudThrum is a native graphical cloud synchronization manager for Googlebooks and desktop Linux, initially wrapping the `abraunegg/onedrive` CLI client in `--monitor` mode.

The G3-A increment replaces the single-file G1–G2 prototype (`qualification/g1-g2/manager.py`, preserved byte-for-byte) with a modular Python 3.13 / PyQt6 architecture that cleanly separates portable domain logic from Qt/Wayland UI and `QProcess` integration.

## 2. Package Layout

```text
src/cloudthrum/
├── __init__.py              # Package metadata (import-safe)
├── app.py                   # Import-safe application entry point & lock guard
├── core/
│   ├── __init__.py
│   ├── controller.py        # MonitorController & BackendProcess protocol
│   ├── decoding.py          # Incremental UTF-8 decoder & bounded line buffer
│   ├── history.py           # Bounded UI/diagnostic line history
│   ├── locking.py           # Per-user advisory flock instance lock
│   ├── logging_utils.py     # Bounded private rotating file logger
│   ├── process_check.py     # Conservative competing-process inspection
│   ├── profile.py           # ProfileConfig model & preflight validation
│   └── state.py             # SyncStateMachine & conservative output parser
└── qt/
    ├── __init__.py
    ├── main_window.py       # CloudThrumWindow (Wayland-ready, async close)
    ├── process_adapter.py   # QtBackendProcess wrapping QProcess
    └── theme.py             # Warm-neutral stylesheet (no blue accents)
```

## 3. Core Design Boundaries

### 3.1 Profile Model (`cloudthrum.core.profile`)

- `ProfileConfig` explicitly models `name`, `display_name`, `config_dir`, `sync_dir`, `state_dir`, `lock_file`, `log_file`, and `backend_executable`.
- G3-A defaults exclusively to the existing personal profile (`~/.config/onedrive-personal`, `~/OneDrive-Personal`, `~/.local/state/onedrive-personal`).
- CloudThrum never reads token contents (`refresh_token`, etc.) and never accesses school accounts.
- `validate_profile_preflight()` verifies the executable, configuration directory, and absence of competing `onedrive` processes before launching.

### 3.2 Single-Instance & Competing Process Protection (`locking.py`, `process_check.py`)

- **Advisory lock**: `InstanceLock` acquires a private per-user `fcntl.flock(LOCK_EX | LOCK_NB)` lock inside a `0o700` state directory (`0o600` lock file) before automatic startup, and holds it for the application's lifetime.
- **Limitation**: External `onedrive` invocations or third-party tools that do not honor CloudThrum's advisory lock can still race; this lock does not claim universal exclusion.
- **Process inspection**: `PgrepProcessInspector` runs `pgrep -x onedrive` (no shell, bounded timeout). If a competing process is detected **or** process inspection fails, CloudThrum conservatively blocks startup and reports an actionable message. CloudThrum **never** kills competing processes.

### 3.3 Subprocess Execution & State Machine (`controller.py`, `state.py`, `process_adapter.py`)

- `QtBackendProcess` invokes `QProcess` with explicit `argv` (`["--confdir=<path>", "--monitor"]`) and no shell.
- On GUI launch, automatic monitoring starts only after preflight passes. Manual start and stop remain available.
- `SyncStateMachine` distinguishes:
  - `STOPPED`
  - `STARTING`
  - `BACKEND_RUNNING`
  - `MONITORING_INITIALIZED`
  - `INITIAL_RECONCILIATION`
  - `SYNCED` (records `last_successful_sync_at` only on explicit completion markers)
  - `DEGRADED` (errors or ambiguous failure signals)
  - `STOPPING`
  - `FAILED`
- Unknown or unparseable output **never** establishes `SYNCED`.
- Unexpected exits (including exit code `0` when stop was not requested) and crashes transition to `FAILED` with explicit `ExitKind` (`NORMAL`, `CRASH`, `UNEXPECTED`). CloudThrum does **not** automatically restart the backend after unexpected exit; `onedrive` handles transient network reconnects internally.

### 3.4 Incremental Decoding, History & Logging (`decoding.py`, `history.py`, `logging_utils.py`)

- `IncrementalLineDecoder` uses `codecs.getincrementaldecoder("utf-8")(errors="replace")` with bounded line buffering and flushes any trailing bytes/partial line on process exit.
- `BoundedLineBuffer` and `QPlainTextEdit.setMaximumBlockCount` bound memory usage.
- `PrivateRotatingLogger` writes to a `0o700` directory / `0o600` rotating log file (`maxBytes`, `backupCount`). I/O or permission errors are captured without crashing the application or blocking shutdown.

### 3.5 Asynchronous Shutdown (`main_window.py`)

- Stopping or closing terminates **only** the owned `QProcess` asynchronously (`terminate()`), with no GUI blocking waits (`waitForFinished`), no automatic `kill()`, and no abandonment on timeout.
- Closing while active prompts for confirmation. When confirmed, the window remains alive with shutdown-pending status until the backend exits cleanly, then closes and releases `InstanceLock`.
- The UI explicitly informs the user that closing stops monitoring and host-level automatic startup is not established.
