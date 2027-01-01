# G3-A-R2 Reversible Frozen-Revision Installation & Verification Guide

> [!WARNING]
> **Do not install or launch the G3-A candidate against your operational OneDrive profile without explicit owner approval.**
> Never overwrite the existing G1–G2 installed application, `~/.config/onedrive-personal`, or any unrecognized existing files.

## 1. Frozen-Revision Candidate Installation (User-Local & Reversible)

Use [scripts/install_g3a_candidate.py](../scripts/install_g3a_candidate.py) with **explicitly supplied** frozen commit and root tree hashes (verified before `git archive` is run). The installer:
- Verifies both `--commit` and `--tree` against the repository before extracting `src`.
- Refuses to overwrite any existing directory, launcher, desktop file, or symlink.
- Writes `install-manifest.json` with SHA-256 hashes and current UID.
- Sets an isolated `PYTHONPATH` pointing only to the extracted versioned `src/` directory (no inherited `PYTHONPATH` ambiguity).

```bash
python3 scripts/install_g3a_candidate.py install \
  --repo /path/to/cloudthrum \
  --commit <FROZEN_COMMIT_SHA> \
  --tree <FROZEN_ROOT_TREE_SHA>
```

## 2. Manifest-Driven Rollback (No Wildcard Deletion)

Rollback independently derives `version_dir`, `launcher`, and `desktop_file` from the manifest's `commit`, `tree`, and home root, reconciles `tag`, verifies mandatory SHA-256 hashes and ownership for every target before any destructive operation, and preserves `install-manifest.json` if any removal fails so rollback can be safely repeated:

```bash
python3 scripts/install_g3a_candidate.py uninstall \
  --manifest ~/.local/share/cloudthrum/versions/g3-a-<short_commit>-<short_tree>/install-manifest.json
```

> [!NOTE]
> Rollback verification narrows TOCTOU and rejects manifest substitution, symlinks, and unexpected files, but cannot provide atomic exclusion against concurrent same-UID filesystem mutations between verification and unlink.

## 3. Apps Lab Native Verification Commands

Run the full portable + Qt-dependent regression suite in Apps Lab Debian 13 (where Python 3.13 and PyQt6 are installed):

```bash
cd /path/to/cloudthrum
sha256sum -c qualification/g1-g2/SHA256SUMS
PYTHONPATH=src python3 -m unittest discover -s tests/portable -v
QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest discover -s tests/qt -v
```
