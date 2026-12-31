# G3-A Reversible Native Installation & Verification Guide

> [!WARNING]
> **Do not install or launch the G3-A candidate against your operational OneDrive profile without explicit owner approval.**
> Never overwrite the existing G1–G2 installed application or `~/.config/onedrive-personal`.

## 1. Candidate Launcher Installation (User-Local & Reversible)

These instructions register a **separate** candidate launcher (`cloudthrum-g3a`) under `~/.local/` so the G1–G2 installation remains completely untouched.

Assuming the repository is at `/path/to/cloudthrum` (for example `/mnt/shared/Documents/Dev/cloudthrum` or your Apps Lab shared mount):

```bash
mkdir -p ~/.local/bin ~/.local/share/applications

cat > ~/.local/bin/cloudthrum-g3a << 'EOF'
#!/usr/bin/env bash
set -euo pipefail
REPO_DIR="/path/to/cloudthrum"
export PYTHONPATH="${REPO_DIR}/src${PYTHONPATH:+:${PYTHONPATH}}"
exec python3 -m cloudthrum.app "$@"
EOF
chmod 0755 ~/.local/bin/cloudthrum-g3a

cat > ~/.local/share/applications/cloudthrum-g3a.desktop << EOF
[Desktop Entry]
Type=Application
Name=CloudThrum (G3-A Candidate)
Comment=Graphical OneDrive monitor (G3-A candidate)
Exec=${HOME}/.local/bin/cloudthrum-g3a
Terminal=false
Categories=Utility;Network;
StartupNotify=true
EOF
chmod 0644 ~/.local/share/applications/cloudthrum-g3a.desktop
```

## 2. Rollback

To completely remove the G3-A candidate launcher without affecting G1–G2 or OneDrive configuration:

```bash
rm -f ~/.local/bin/cloudthrum-g3a
rm -f ~/.local/share/applications/cloudthrum-g3a.desktop
```

## 3. Apps Lab Native Verification Commands

Run the full portable + Qt-dependent regression suite in Apps Lab Debian 13 (where Python 3.13 and PyQt6 are installed):

```bash
cd /path/to/cloudthrum
sha256sum -c qualification/g1-g2/SHA256SUMS
PYTHONPATH=src python3 -m unittest discover -s tests/portable -v
QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest discover -s tests/qt -v
```

## 4. Physical Googlebook Qualification Checklist (Pending Owner Execution)

1. **Automatic launch**: Launch `CloudThrum (G3-A Candidate)` from the desktop launcher; verify preflight passes and monitoring starts automatically.
2. **Duplicate rejection**: Attempt to launch a second instance; verify the advisory lock rejects it cleanly without disrupting the running instance.
3. **Initial sync & state reporting**: Verify status transitions through initialization/reconciliation to synchronized status.
4. **Minimization & terminal independence**: Minimize the window and close any launcher terminal; verify monitoring continues uninterrupted.
5. **Synthetic folder changes**: Verify remote and local changes in a synthetic test folder synchronize cleanly.
6. **Graceful stop & close**: Stop monitoring and close the window; verify asynchronous shutdown completes with exit code `0` and no orphan `onedrive` process.
7. **Rollback**: Execute the rollback commands above and verify clean removal.
