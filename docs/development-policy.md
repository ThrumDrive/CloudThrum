# CloudThrum Development Policy

This document completes the M0 foundation policy requirements for Issue #1.

## 1. Security & Privacy

- **Zero credential/data commits**: Never commit authentication tokens, refresh tokens, `auth_receipt.json`, synchronization databases (`*.sqlite3`, `*.db`), personal documents, school records, or unsanitized real account logs.
- **No token inspection**: Application code must never read or parse `onedrive` token files.
- **Private runtime artifacts**: State directories must use `0o700` permissions; lock and log files must use `0o600` permissions.
- **Sanitized reporting**: Never publish raw real logs in issues, pull requests, or documentation.

## 2. Historical Prototype Preservation

- `qualification/g1-g2/` is the frozen G1–G2 qualification baseline and must remain **byte-for-byte unchanged**.
- Integrity is verified with:
  ```bash
  sha256sum -c qualification/g1-g2/SHA256SUMS
  ```

## 3. Testing Policy

- **Synthetic isolation**: Automated tests must use exclusively synthetic temporary profiles, temporary directories, and fake subprocesses. Never execute real `onedrive`, modify real `~/.config/onedrive-personal`, or touch school accounts.
- **Portable vs. Qt-dependent suites**:
  - `tests/portable/`: Standard-library `unittest` suite covering domain logic, state machine, locking, decoding, logging, preflight, and historical checksums. Must pass in headless Python 3.13 environments without PyQt6.
  - `tests/qt/`: PyQt6 integration suite exercising `QProcess` with fake executables and `CloudThrumWindow` lifecycle behavior. Must be executed in the native Linux/Apps Lab environment with PyQt6 installed.
- **Honest reporting**: Tests that cannot run in a given environment must be reported as `NOT RUN — NATIVE ENVIRONMENT REQUIRED`, never as passing or skipped-as-pass.

## 4. Branching, Dependencies & Licensing

- **Workflow**: Develop in feature branches and open draft PRs against `main`. Do not merge or close umbrella issues without independent review and owner physical acceptance.
- **Dependencies**: Use existing system Python 3.13 and PyQt6 (`6.9.0` / Qt `6.8.2` on Apps Lab Debian 13). Do not add unnecessary third-party runtime dependencies.
- **License**: CloudThrum is licensed under `GPL-3.0-only` (`LICENSE`). All new source files and third-party dependencies must remain compatible with `GPL-3.0-only`.
