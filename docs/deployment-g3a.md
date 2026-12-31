# G3-A-R1 Reversible Frozen-Revision Installation & Verification Guide

> [!WARNING]
> **Do not install or launch the G3-A candidate against your operational OneDrive profile without explicit owner approval.**
> Never overwrite the existing G1–G2 installed application, `~/.config/onedrive-personal`, or any unrecognized existing files.

## 1. Frozen-Revision Candidate Installation (User-Local & Reversible)

Install from the **exact frozen git commit** into a separate versioned user-local directory (never pointing a launcher at a mutable git checkout):

```bash
set -euo pipefail
REPO_DIR="/path/to/cloudthrum"
COMMIT_SHA="8d9fda2966c4c15e02f6d213050952b1a2a2d83a"
VERSION_DIR="${HOME}/.local/share/cloudthrum/versions/g3-a-r1-${COMMIT_SHA:0:7}"
LAUNCHER="${HOME}/.local/bin/cloudthrum-g3a-r1"
DESKTOP_FILE="${HOME}/.local/share/applications/cloudthrum-g3a-r1.desktop"

for target in "${VERSION_DIR}" "${LAUNCHER}" "${DESKTOP_FILE}"; do
  if [ -e "${target}" ] || [ -L "${target}" ]; then
    echo "Refusing to overwrite existing path: ${target}" >&2
    exit 1
  fi
done

mkdir -p "${VERSION_DIR}" "${HOME}/.local/bin" "${HOME}/.local/share/applications"
git -C "${REPO_DIR}" archive --format=tar "${COMMIT_SHA}" src | tar -xf - -C "${VERSION_DIR}"

cat > "${LAUNCHER}" << EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="${VERSION_DIR}/src\${PYTHONPATH:+:\${PYTHONPATH}}"
exec python3 -m cloudthrum.app "\$@"
EOF
chmod 0755 "${LAUNCHER}"

cat > "${DESKTOP_FILE}" << EOF
[Desktop Entry]
Type=Application
Name=CloudThrum (G3-A-R1 Candidate)
Comment=Graphical OneDrive monitor (G3-A-R1 frozen candidate)
Exec=${LAUNCHER}
Terminal=false
Categories=Utility;Network;
StartupNotify=true
EOF
chmod 0644 "${DESKTOP_FILE}"
```

## 2. Rollback

To completely remove the G3-A-R1 candidate installation without affecting G1–G2 or OneDrive configuration:

```bash
rm -f "${HOME}/.local/bin/cloudthrum-g3a-r1"
rm -f "${HOME}/.local/share/applications/cloudthrum-g3a-r1.desktop"
rm -rf "${HOME}/.local/share/cloudthrum/versions/g3-a-r1-"*
```

## 3. Apps Lab Native Verification Commands

Run the full portable + Qt-dependent regression suite in Apps Lab Debian 13 (where Python 3.13 and PyQt6 are installed):

```bash
cd /path/to/cloudthrum
sha256sum -c qualification/g1-g2/SHA256SUMS
PYTHONPATH=src python3 -m unittest discover -s tests/portable -v
QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest discover -s tests/qt -v
```
