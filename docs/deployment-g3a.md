# G3-A Reversible Frozen-Revision Installation, Upgrade & Cleanup Policy

> [!WARNING]
> **Do not install, uninstall, or launch against your operational OneDrive profile without explicit owner approval.**
> Never modify or remove `onedrive`, `~/.config/onedrive-personal`, `~/OneDrive-Personal`, `~/.local/state/onedrive-personal`, credentials, synchronization databases, or school-account resources.

## 1. Frozen-Revision Candidate Installation

Use [scripts/install_g3a_candidate.py](../scripts/install_g3a_candidate.py) with **explicitly supplied** frozen commit and root tree hashes:
- Verifies `--commit` and `--tree` against `--repo` and reconstructs the exact `src/` SHA-256 inventory before extraction.
- Rejects any symlink along the `home` → target ancestor hierarchy and refuses to overwrite existing paths.
- Writes `install-manifest.json` with full identity, UID, and mandatory SHA-256 hashes.
- Configures the launcher with `PYTHONDONTWRITEBYTECODE=1`, `python3 -B`, and an isolated `PYTHONPATH` pointing only to the extracted versioned `src/` directory.

```bash
python3 scripts/install_g3a_candidate.py install \
  --repo /path/to/cloudthrum \
  --commit <FROZEN_COMMIT_SHA> \
  --tree <FROZEN_ROOT_TREE_SHA>
```

## 2. Manifest-Driven Rollback & Partial-Failure Recovery

Rollback requires `--repo` and validates:
- No symlink ancestors from `--home` down to every installation path.
- `version_dir`, `launcher`, and `desktop_file` independently derived from `(home, commit, tree)` and reconciled with `tag`.
- Complete manifest fields, mandatory 64-char SHA-256 hashes, launcher/desktop template hashes, and exact frozen-source inventory reconciliation against `--repo`.
- No unexpected directories, special files, symlinks, or unverified bytecode inside `version_dir`.
- Every removal target before the first `unlink()`.

`install-manifest.json` is unlinked only after all installed files, verified `src/**/__pycache__/*.pyc` bytecode, and subdirectories under `version_dir` are removed. Before unlinking `install-manifest.json` and calling `rmdir(version_dir)`, a bounded recovery receipt (`.<tag>.recovery-receipt.json`) is created exclusively (`O_CREAT | O_EXCL | O_NOFOLLOW`, `0o600`) in `versions/` and removed only after `rmdir(version_dir)` succeeds. Existing receipts are never overwritten, and recovery requires an explicit `--home` root, `--repo` Git identity reconciliation, and absence of remaining launcher/desktop/directory artifacts:

```bash
python3 scripts/install_g3a_candidate.py uninstall \
  --repo /path/to/cloudthrum \
  --manifest ~/.local/share/cloudthrum/versions/g3-a-<short_commit>-<short_tree>/install-manifest.json
```

> [!NOTE]
> User-space validation narrows TOCTOU and rejects symlinks, foreign roots, and modified/unexpected files, but cannot provide atomic exclusion against concurrent same-UID filesystem mutations between verification and `unlink()` / `rmdir()`.

## 3. Ongoing Upgrade Policy

1. **Install verified successor**: Install the new frozen candidate side-by-side (`install --repo ... --commit <NEW_COMMIT> --tree <NEW_TREE>`). Do not uninstall the active version before successor acceptance.
2. **Qualify side-by-side**: Verify the active version via its launcher tag (`cloudthrum-g3-a-<short_commit>-<short_tree>`) and `install-manifest.json`, and complete native + physical qualification.
3. **Retire previous version**: After successor acceptance, run `uninstall --repo ... --manifest <OLD_MANIFEST>`.
4. **Verify clean single-version state**: Confirm only the accepted version remains under `~/.local/share/cloudthrum/versions/`, `~/.local/bin/`, and `~/.local/share/applications/`.

## 4. Proposed Legacy Cleanup Procedure (Apps Lab — Owner-Executed)

Retain the accepted R6 baseline (`g3-a-8e4f902-37bcca4`) and remove only obsolete R4 (`g3-a-d00594b-a6f4ebd`) and the historical G1–G2 prototype:

```bash
# 1. Verify active R6 installation is present before cleanup
ls -la ~/.local/share/cloudthrum/versions/g3-a-8e4f902-37bcca4/install-manifest.json

# 2. Remove legacy R4 installation (reconstructs frozen R4 source from commit d00594bb27bf85acf37f8d8d41f0f6beaf1da5b8)
python3 scripts/install_g3a_candidate.py cleanup-r4 --repo /path/to/cloudthrum

# 3. Inspect historical G1-G2 desktop entry read-only to establish its exact SHA-256
cat ~/.local/share/applications/onedrive-manager.desktop
sha256sum ~/.local/share/applications/onedrive-manager.desktop

# 4. Remove historical G1-G2 prototype installation (verifies manager.py SHA-256 8a45ad572a1feb4ae429d6e44bdc1d925a39e9add65bb2617cbb6df54de11dc6 and exact desktop SHA-256)
python3 scripts/install_g3a_candidate.py cleanup-g1-g2 --desktop-sha256 <EXACT_DESKTOP_SHA256>

# 5. Verify only R6 remains
ls -la ~/.local/share/cloudthrum/versions/ ~/.local/bin/ ~/.local/share/applications/
```

## 5. Apps Lab Native Verification Commands

```bash
cd /path/to/cloudthrum
sha256sum -c qualification/g1-g2/SHA256SUMS
PYTHONPATH=src python3 -m unittest discover -s tests/portable -v
QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -m unittest discover -s tests/qt -v
```
