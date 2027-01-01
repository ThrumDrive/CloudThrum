#!/usr/bin/env python3
"""Reversible user-local installer, rollback, and legacy cleanup for CloudThrum."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import tarfile
from pathlib import Path

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_TAG_RE = re.compile(r"^g3-a-[0-9a-f]{7}-[0-9a-f]{7}$")
_PYC_RE = re.compile(r"^(.+)\.cpython-\d+(?:-pytest-[^./]+)?\.pyc$")
_MAX_METADATA_BYTES = 256 * 1024

R4_COMMIT = "d00594bb27bf85acf37f8d8d41f0f6beaf1da5b8"
R4_TREE = "a6f4ebd944e9da20f54a47326c39a73c3b2386b4"
G1_G2_MANAGER_SHA256 = (
    "8a45ad572a1feb4ae429d6e44bdc1d925a39e9add65bb2617cbb6df54de11dc6"
)


class InstallError(RuntimeError):
    """Raised when frozen-revision verification, installation, or rollback fails."""


def _git_rev_parse(repo: Path, rev: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", rev],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise InstallError(f"Git rev-parse failed for '{rev}': {proc.stderr.strip()}")
    return proc.stdout.strip()


def _validate_no_symlink_ancestors(target: Path, home: Path) -> None:
    """Reject symlinks and unsafe ownership along `home` -> `target`."""
    if home.is_symlink():
        raise InstallError(f"Home directory must not be a symlink: {home}")
    if not home.exists() or not home.is_dir():
        raise InstallError(f"Authorized home directory does not exist: {home}")

    home_resolved = home.resolve()
    try:
        rel = target.relative_to(home)
    except ValueError as exc:
        raise InstallError(f"Target {target} is outside authorized home {home}") from exc

    uid = os.getuid() if hasattr(os, "getuid") else None
    cur = home_resolved
    st_home = os.lstat(cur)
    if uid is not None and st_home.st_uid != uid:
        raise InstallError(f"Unsafe UID on home directory {cur}")

    for part in rel.parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode):
            raise InstallError(f"Refusing symlink in path hierarchy: {cur}")
        if uid is not None and st.st_uid != uid:
            raise InstallError(f"Unsafe UID on ancestor/target path {cur}")


def _ensure_not_exists(path: Path) -> None:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return
    raise InstallError(f"Refusing to overwrite existing path: {path}")


def _validate_owned_regular_file(path: Path, label: str) -> None:
    """Complementary lstat+fstat validation rejecting symlinks, hardlinks, and special files."""
    try:
        pre = os.lstat(path)
    except FileNotFoundError as exc:
        raise InstallError(f"Expected regular {label} does not exist: {path}") from exc

    if stat.S_ISLNK(pre.st_mode):
        raise InstallError(f"Refusing symlink {label}: {path}")
    if not stat.S_ISREG(pre.st_mode):
        raise InstallError(f"{label} is not a regular file: {path}")
    if pre.st_nlink != 1:
        raise InstallError(f"Refusing hardlinked {label} (nlink={pre.st_nlink}): {path}")
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is not None and pre.st_uid != uid:
        raise InstallError(f"{label} UID does not match current user: {path}")


def _read_owned_regular_json(path: Path, label: str) -> dict:
    """Safely open and parse a bounded JSON metadata file using lstat+fstat."""
    _validate_owned_regular_file(path, label)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        pst = os.lstat(path)
        uid = os.getuid() if hasattr(os, "getuid") else None
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            raise InstallError(f"Unsafe descriptor for {label}: {path}")
        if uid is not None and fst.st_uid != uid:
            raise InstallError(f"Unsafe UID on {label}: {path}")
        if (pst.st_dev, pst.st_ino) != (fst.st_dev, fst.st_ino):
            raise InstallError(f"{label} pathname was replaced after open: {path}")
        if fst.st_size > _MAX_METADATA_BYTES:
            raise InstallError(f"{label} exceeds maximum metadata size: {path}")
        raw = os.read(fd, _MAX_METADATA_BYTES + 1)
        if len(raw) > _MAX_METADATA_BYTES:
            raise InstallError(f"{label} exceeds maximum metadata size: {path}")
    finally:
        os.close(fd)

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"Malformed {label} {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise InstallError(f"{label} root must be a JSON object.")
    return parsed


def _write_exclusive_receipt(receipt_path: Path, payload: dict) -> None:
    """Atomically create a new 0o600 recovery receipt with O_CREAT|O_EXCL."""
    _ensure_not_exists(receipt_path)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(receipt_path, flags, 0o600)
    try:
        fst = os.fstat(fd)
        pst = os.lstat(receipt_path)
        uid = os.getuid() if hasattr(os, "getuid") else None
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            raise InstallError(f"Unsafe recovery receipt created: {receipt_path}")
        if uid is not None and fst.st_uid != uid:
            raise InstallError(f"Unsafe UID on recovery receipt: {receipt_path}")
        if (pst.st_dev, pst.st_ino) != (fst.st_dev, fst.st_ino):
            raise InstallError(f"Recovery receipt replaced after create: {receipt_path}")
        os.fchmod(fd, 0o600)
        data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        written = 0
        while written < len(data):
            written += os.write(fd, data[written:])
    except Exception:
        os.close(fd)
        try:
            receipt_path.unlink()
        except OSError:
            pass
        raise
    os.close(fd)


def _derive_install_paths(home: Path, commit: str, tree: str) -> tuple[str, Path, Path, Path]:
    if not _HEX40_RE.match(commit):
        raise InstallError(f"Invalid full commit SHA: {commit!r}")
    if not _HEX40_RE.match(tree):
        raise InstallError(f"Invalid full tree SHA: {tree!r}")
    tag = f"g3-a-{commit[:7]}-{tree[:7]}"
    version_dir = home / ".local" / "share" / "cloudthrum" / "versions" / tag
    launcher = home / ".local" / "bin" / f"cloudthrum-{tag}"
    desktop_file = home / ".local" / "share" / "applications" / f"cloudthrum-{tag}.desktop"
    return tag, version_dir, launcher, desktop_file


def _expected_launcher_and_desktop(
    tag: str, version_dir: Path, launcher: Path, legacy_r4: bool = False
) -> tuple[bytes, bytes]:
    if legacy_r4:
        launcher_text = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f'export PYTHONPATH="{version_dir / "src"}"\n'
            'exec python3 -m cloudthrum.app "$@"\n'
        )
    else:
        launcher_text = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "export PYTHONDONTWRITEBYTECODE=1\n"
            f'export PYTHONPATH="{version_dir / "src"}"\n'
            'exec python3 -B -m cloudthrum.app "$@"\n'
        )
    desktop_text = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name=CloudThrum ({tag})\n"
        "Comment=Graphical OneDrive monitor (frozen candidate)\n"
        f"Exec={launcher}\n"
        "Terminal=false\n"
        "Categories=Utility;Network;\n"
        "StartupNotify=true\n"
    )
    return launcher_text.encode("utf-8"), desktop_text.encode("utf-8")


def _reconstruct_frozen_src_hashes(repo: Path, commit: str, tree: str) -> dict[str, str]:
    """Verify commit/tree in `repo` and compute exact expected `src/` SHA-256 map."""
    actual_commit = _git_rev_parse(repo, f"{commit}^{{commit}}")
    if actual_commit != commit:
        raise InstallError(f"Commit mismatch: expected {commit}, got {actual_commit}")
    actual_tree = _git_rev_parse(repo, f"{commit}^{{tree}}")
    if actual_tree != tree:
        raise InstallError(f"Tree mismatch: expected {tree}, got {actual_tree}")

    archive_proc = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", commit, "src"],
        capture_output=True,
        check=False,
    )
    if archive_proc.returncode != 0:
        raise InstallError(
            f"git archive failed: {archive_proc.stderr.decode('utf-8', 'replace')}"
        )

    expected: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(archive_proc.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise InstallError(f"Refusing link member in archive: {member.name}")
            if Path(member.name).is_absolute() or ".." in Path(member.name).parts:
                raise InstallError(f"Unsafe archive member path: {member.name}")
            if member.isfile():
                extracted = tf.extractfile(member)
                assert extracted is not None
                expected[member.name] = hashlib.sha256(extracted.read()).hexdigest()
    if not expected:
        raise InstallError(f"Frozen archive for {commit} contained no source files.")
    return expected


def install_frozen_candidate(
    repo: Path,
    commit: str,
    tree: str,
    home: Path,
) -> Path:
    """Verify commit/tree, extract via git archive, and write manifest + launcher."""
    expected_src = _reconstruct_frozen_src_hashes(repo, commit, tree)
    tag, version_dir, launcher, desktop_file = _derive_install_paths(home, commit, tree)

    for target in (version_dir, launcher, desktop_file):
        _validate_no_symlink_ancestors(target, home)
        _ensure_not_exists(target)

    archive_proc = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", commit, "src"],
        capture_output=True,
        check=False,
    )
    if archive_proc.returncode != 0:
        raise InstallError(
            f"git archive failed: {archive_proc.stderr.decode('utf-8', 'replace')}"
        )

    version_dir.mkdir(mode=0o755, parents=True, exist_ok=False)
    launcher.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    desktop_file.parent.mkdir(mode=0o755, parents=True, exist_ok=True)

    with tarfile.open(fileobj=io.BytesIO(archive_proc.stdout), mode="r:") as tf:
        tf.extractall(path=version_dir, filter="data")

    extracted_files: dict[str, str] = {}
    for file_path in sorted(version_dir.rglob("*")):
        if file_path.is_file():
            rel = str(file_path.relative_to(version_dir))
            extracted_files[rel] = hashlib.sha256(file_path.read_bytes()).hexdigest()

    if extracted_files != expected_src:
        raise InstallError("Extracted source inventory failed frozen-source verification.")

    launcher_bytes, desktop_bytes = _expected_launcher_and_desktop(
        tag, version_dir, launcher, legacy_r4=False
    )
    launcher.write_bytes(launcher_bytes)
    os.chmod(launcher, 0o755)
    desktop_file.write_bytes(desktop_bytes)
    os.chmod(desktop_file, 0o644)

    manifest_path = version_dir / "install-manifest.json"
    manifest = {
        "commit": commit,
        "tree": tree,
        "tag": tag,
        "version_dir": str(version_dir),
        "launcher": str(launcher),
        "launcher_sha256": hashlib.sha256(launcher_bytes).hexdigest(),
        "desktop_file": str(desktop_file),
        "desktop_sha256": hashlib.sha256(desktop_bytes).hexdigest(),
        "uid": os.getuid() if hasattr(os, "getuid") else None,
        "files": extracted_files,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    os.chmod(manifest_path, 0o644)
    return manifest_path


def _collect_verified_targets_and_bytecode(
    version_dir_resolved: Path,
    manifest_path: Path,
    frozen_src: dict[str, str],
) -> list[Path]:
    """Verify installed files, expected dirs, and candidate-owned `__pycache__/*.pyc`."""
    removal_targets: list[Path] = []
    verified_paths: list[Path] = []
    expected_dirs: set[Path] = {version_dir_resolved}
    allowed_py_stems: dict[Path, set[str]] = {}

    for rel, expected_sha in frozen_src.items():
        if not isinstance(rel, str) or not isinstance(expected_sha, str) or not _HEX64_RE.match(expected_sha):
            raise InstallError(f"Invalid source inventory entry for {rel!r}.")
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise InstallError(f"Unsafe relative path: {rel}")
        candidate = (version_dir_resolved / rel).resolve()
        if version_dir_resolved not in candidate.parents:
            raise InstallError(f"Refusing path outside version_dir: {candidate}")

        cur_parent = candidate.parent
        while cur_parent != version_dir_resolved:
            expected_dirs.add(cur_parent)
            cur_parent = cur_parent.parent

        if candidate.suffix == ".py":
            allowed_py_stems.setdefault(candidate.parent, set()).add(candidate.stem)

        if candidate.is_symlink():
            raise InstallError(f"Refusing symlink installed file: {candidate}")
        if candidate.exists():
            _validate_owned_regular_file(candidate, f"installed file {rel}")
            if hashlib.sha256(candidate.read_bytes()).hexdigest() != expected_sha:
                raise InstallError(
                    f"Modified installed file detected; refusing rollback: {candidate}"
                )
            verified_paths.append(candidate)
            removal_targets.append(candidate)

    allowed_pycache_dirs = {
        py_dir / "__pycache__" for py_dir in allowed_py_stems
    }
    expected_set = set(verified_paths) | {manifest_path.resolve()}

    for item in version_dir_resolved.rglob("*"):
        if item.is_symlink():
            raise InstallError(f"Refusing unexpected symlink inside version_dir: {item}")
        st = os.lstat(item)
        if stat.S_ISDIR(st.st_mode):
            resolved_dir = item.resolve()
            if resolved_dir not in expected_dirs and resolved_dir not in allowed_pycache_dirs:
                raise InstallError(
                    f"Unexpected directory inside version_dir; refusing rollback: {item}"
                )
            continue
        if not stat.S_ISREG(st.st_mode):
            raise InstallError(
                f"Refusing special file inside version_dir: {item}"
            )
        resolved = item.resolve()
        if resolved in expected_set:
            continue
        pycache_dir = resolved.parent
        if pycache_dir in allowed_pycache_dirs:
            match = _PYC_RE.match(resolved.name)
            if match and match.group(1) in allowed_py_stems.get(pycache_dir.parent, set()):
                removal_targets.append(resolved)
                continue
        raise InstallError(
            f"Unexpected or unverified file inside version_dir; refusing rollback: {item}"
        )
    return removal_targets


def _receipt_path_for(version_dir_resolved: Path) -> Path:
    return version_dir_resolved.parent / f".{version_dir_resolved.name}.recovery-receipt.json"


def _execute_manifest_last_removal(
    removal_targets: list[Path],
    version_dir_resolved: Path,
    manifest_path: Path | None,
    commit: str,
    tree: str,
    tag: str,
) -> None:
    """Remove files/subdirs first; create exclusive receipt before final dir removal."""
    receipt_path = _receipt_path_for(version_dir_resolved)
    _ensure_not_exists(receipt_path)

    file_errors: list[str] = []
    for target in removal_targets:
        try:
            target.unlink()
        except OSError as exc:
            file_errors.append(f"{target}: {exc}")

    if file_errors:
        raise InstallError(
            "Partial rollback failure (manifest preserved for recovery): "
            + "; ".join(file_errors)
        )

    dir_errors: list[str] = []
    for root, dirs, _files in os.walk(version_dir_resolved, topdown=False):
        for d in dirs:
            dp = Path(root) / d
            if dp.is_dir():
                try:
                    dp.rmdir()
                except OSError as exc:
                    dir_errors.append(f"{dp}: {exc}")

    if dir_errors:
        raise InstallError(
            "Partial directory cleanup failure (manifest preserved for recovery): "
            + "; ".join(dir_errors)
        )

    _write_exclusive_receipt(
        receipt_path,
        {
            "commit": commit,
            "tree": tree,
            "tag": tag,
            "version_dir": str(version_dir_resolved),
            "uid": os.getuid() if hasattr(os, "getuid") else None,
        },
    )

    if manifest_path is not None and manifest_path.exists():
        try:
            manifest_path.unlink()
        except OSError as exc:
            raise InstallError(
                f"Partial rollback failure removing manifest {manifest_path} "
                f"(recovery receipt preserved at {receipt_path}): {exc}"
            ) from exc

    if version_dir_resolved.is_dir():
        try:
            version_dir_resolved.rmdir()
        except OSError as exc:
            raise InstallError(
                f"Final directory removal failed (recovery receipt preserved at "
                f"{receipt_path}): {exc}"
            ) from exc

    if receipt_path.exists():
        receipt_path.unlink()


def _recover_from_receipt(receipt_path: Path, repo: Path, home: Path) -> None:
    """Complete interrupted final-directory removal with full Git & artifact checks."""
    _validate_no_symlink_ancestors(receipt_path, home)
    receipt = _read_owned_regular_json(receipt_path, "recovery receipt")

    required = {"commit", "tree", "tag", "version_dir", "uid"}
    if not required.issubset(receipt.keys()):
        raise InstallError("Recovery receipt missing required fields.")

    uid = os.getuid() if hasattr(os, "getuid") else None
    if receipt["uid"] is not None and uid is not None and receipt["uid"] != uid:
        raise InstallError("Recovery receipt UID mismatch.")

    commit = receipt["commit"]
    tree = receipt["tree"]
    if not isinstance(commit, str) or not isinstance(tree, str):
        raise InstallError("Recovery receipt identity fields must be strings.")

    # Independently reconcile frozen Git identity before any removal.
    _reconstruct_frozen_src_hashes(repo, commit, tree)

    tag, expected_vdir, expected_launcher, expected_desktop = _derive_install_paths(
        home, commit, tree
    )
    if receipt["tag"] != tag or receipt["version_dir"] != str(expected_vdir):
        raise InstallError("Recovery receipt identity mismatch.")
    if receipt_path.resolve() != _receipt_path_for(expected_vdir.resolve()):
        raise InstallError("Recovery receipt path mismatch.")

    for target in (expected_vdir, expected_launcher, expected_desktop):
        _validate_no_symlink_ancestors(target, home)

    if expected_launcher.exists() or expected_launcher.is_symlink():
        raise InstallError(
            f"Cannot complete receipt recovery while launcher remains: {expected_launcher}"
        )
    if expected_desktop.exists() or expected_desktop.is_symlink():
        raise InstallError(
            f"Cannot complete receipt recovery while desktop entry remains: {expected_desktop}"
        )

    if expected_vdir.exists():
        if expected_vdir.is_symlink() or not expected_vdir.is_dir():
            raise InstallError(f"Invalid version_dir during recovery: {expected_vdir}")
        if list(expected_vdir.iterdir()):
            raise InstallError(
                f"Refusing empty-directory recovery on non-empty directory: {expected_vdir}"
            )
        expected_vdir.rmdir()
    receipt_path.unlink()


def uninstall_frozen_candidate(
    manifest_path: Path,
    repo: Path,
    home: Path | None = None,
) -> None:
    """Require explicit home, repo verification, and safe rollback/recovery."""
    effective_home = home if home is not None else Path.home()
    _validate_no_symlink_ancestors(manifest_path, effective_home)

    # Support resuming final-directory recovery when manifest was already removed.
    if not manifest_path.exists() and not manifest_path.is_symlink():
        tag_dir = manifest_path.parent
        receipt_candidate = tag_dir.parent / f".{tag_dir.name}.recovery-receipt.json"
        if receipt_candidate.exists() or receipt_candidate.is_symlink():
            _recover_from_receipt(receipt_candidate, repo=repo, home=effective_home)
            return

    manifest = _read_owned_regular_json(manifest_path, "manifest")

    required_keys = {
        "commit",
        "tree",
        "tag",
        "version_dir",
        "launcher",
        "launcher_sha256",
        "desktop_file",
        "desktop_sha256",
        "uid",
        "files",
    }
    missing = required_keys - set(manifest.keys())
    if missing:
        raise InstallError(f"Manifest missing required fields: {sorted(missing)}")

    expected_uid = manifest["uid"]
    if expected_uid is not None and hasattr(os, "getuid") and expected_uid != os.getuid():
        raise InstallError("Manifest UID does not match current user.")

    commit = manifest["commit"]
    tree = manifest["tree"]
    tag = manifest["tag"]
    if not isinstance(commit, str) or not isinstance(tree, str) or not isinstance(tag, str):
        raise InstallError("Manifest identity fields must be strings.")

    expected_tag, expected_vdir, expected_launcher, expected_desktop = _derive_install_paths(
        effective_home, commit, tree
    )
    if tag != expected_tag or not _TAG_RE.match(tag):
        raise InstallError(
            f"Manifest tag {tag!r} does not reconcile with commit/tree ({expected_tag!r})."
        )

    for target in (expected_vdir, expected_launcher, expected_desktop):
        _validate_no_symlink_ancestors(target, effective_home)

    if manifest["version_dir"] != str(expected_vdir):
        raise InstallError("Manifest version_dir does not match derived installation root.")
    if manifest["launcher"] != str(expected_launcher):
        raise InstallError("Manifest launcher path does not match derived launcher.")
    if manifest["desktop_file"] != str(expected_desktop):
        raise InstallError("Manifest desktop_file path does not match derived desktop entry.")

    if expected_vdir.is_symlink() or not expected_vdir.is_dir():
        raise InstallError(f"Invalid version_dir: {expected_vdir}")
    version_dir_resolved = expected_vdir.resolve()
    if manifest_path.resolve() != version_dir_resolved / "install-manifest.json":
        raise InstallError("Manifest is not located inside its derived version_dir.")

    for hash_key in ("launcher_sha256", "desktop_sha256"):
        h = manifest[hash_key]
        if not isinstance(h, str) or not _HEX64_RE.match(h):
            raise InstallError(f"Invalid or missing mandatory hash '{hash_key}'.")

    expected_launcher_bytes, expected_desktop_bytes = _expected_launcher_and_desktop(
        tag, expected_vdir, expected_launcher, legacy_r4=False
    )
    if manifest["launcher_sha256"] != hashlib.sha256(expected_launcher_bytes).hexdigest():
        raise InstallError("Manifest launcher_sha256 does not match expected launcher template.")
    if manifest["desktop_sha256"] != hashlib.sha256(expected_desktop_bytes).hexdigest():
        raise InstallError("Manifest desktop_sha256 does not match expected desktop template.")

    recorded_files = manifest["files"]
    if not isinstance(recorded_files, dict) or not recorded_files:
        raise InstallError("Manifest 'files' must be a non-empty mapping.")

    frozen_src = _reconstruct_frozen_src_hashes(repo, commit, tree)
    if recorded_files != frozen_src:
        raise InstallError("Manifest source inventory does not match frozen git source.")

    removal_targets: list[Path] = []
    for path, hash_val, label in (
        (expected_launcher, manifest["launcher_sha256"], "launcher"),
        (expected_desktop, manifest["desktop_sha256"], "desktop file"),
    ):
        if path.is_symlink():
            raise InstallError(f"Refusing symlink {label}: {path}")
        if path.exists():
            _validate_owned_regular_file(path, label)
            if hashlib.sha256(path.read_bytes()).hexdigest() != hash_val:
                raise InstallError(f"Modified {label} detected; refusing rollback: {path}")
            removal_targets.append(path)

    removal_targets.extend(
        _collect_verified_targets_and_bytecode(
            version_dir_resolved, manifest_path, frozen_src
        )
    )
    _execute_manifest_last_removal(
        removal_targets, version_dir_resolved, manifest_path, commit, tree, tag
    )


def _cleanup_legacy_candidate(
    repo: Path,
    commit: str,
    tree: str,
    home: Path,
) -> None:
    """Safely remove an exact legacy R4-style candidate using frozen-source hashes."""
    tag, expected_vdir, expected_launcher, expected_desktop = _derive_install_paths(
        home, commit, tree
    )
    for target in (expected_vdir, expected_launcher, expected_desktop):
        _validate_no_symlink_ancestors(target, home)

    receipt_candidate = (
        home / ".local" / "share" / "cloudthrum" / "versions" / f".{tag}.recovery-receipt.json"
    )
    if not expected_vdir.exists() and (receipt_candidate.exists() or receipt_candidate.is_symlink()):
        _recover_from_receipt(receipt_candidate, repo=repo, home=home)
        return

    if expected_vdir.is_symlink() or not expected_vdir.is_dir():
        raise InstallError(f"Legacy version_dir not found or invalid: {expected_vdir}")

    frozen_src = _reconstruct_frozen_src_hashes(repo, commit, tree)
    manifest_path = expected_vdir / "install-manifest.json"
    if manifest_path.exists():
        manifest = _read_owned_regular_json(manifest_path, "legacy manifest")
        if manifest.get("commit") != commit or manifest.get("tree") != tree:
            raise InstallError("Legacy manifest identity mismatch.")
        if manifest.get("files") != frozen_src:
            raise InstallError("Legacy manifest inventory does not match frozen source.")

    expected_launcher_bytes, expected_desktop_bytes = _expected_launcher_and_desktop(
        tag, expected_vdir, expected_launcher, legacy_r4=True
    )

    removal_targets: list[Path] = []
    for path, expected_bytes, label in (
        (expected_launcher, expected_launcher_bytes, "legacy launcher"),
        (expected_desktop, expected_desktop_bytes, "legacy desktop file"),
    ):
        if path.is_symlink():
            raise InstallError(f"Refusing symlink {label}: {path}")
        if path.exists():
            _validate_owned_regular_file(path, label)
            if path.read_bytes() != expected_bytes:
                raise InstallError(f"Modified {label} detected; refusing cleanup: {path}")
            removal_targets.append(path)

    removal_targets.extend(
        _collect_verified_targets_and_bytecode(
            expected_vdir.resolve(), manifest_path, frozen_src
        )
    )
    _execute_manifest_last_removal(
        removal_targets,
        expected_vdir.resolve(),
        manifest_path if manifest_path.exists() else None,
        commit,
        tree,
        tag,
    )


def cleanup_legacy_r4(repo: Path, home: Path) -> None:
    """Safely remove the exact legacy R4 installation."""
    _cleanup_legacy_candidate(repo, R4_COMMIT, R4_TREE, home)


def cleanup_legacy_prototype(home: Path, desktop_sha256: str) -> None:
    """Safely remove the historical G1-G2 prototype with exact SHA-256 verification."""
    if not _HEX64_RE.match(desktop_sha256):
        raise InstallError(
            "cleanup-g1-g2 requires an exact 64-char SHA-256 for onedrive-manager.desktop."
        )

    proto_dir = home / ".local" / "share" / "onedrive-manager"
    manager_py = proto_dir / "manager.py"
    desktop_file = home / ".local" / "share" / "applications" / "onedrive-manager.desktop"

    for target in (proto_dir, manager_py, desktop_file):
        _validate_no_symlink_ancestors(target, home)

    if proto_dir.exists():
        if proto_dir.is_symlink() or not proto_dir.is_dir():
            raise InstallError(f"Invalid prototype directory: {proto_dir}")
        for item in proto_dir.iterdir():
            if item.is_symlink():
                raise InstallError(f"Refusing symlink inside prototype directory: {item}")
            if item.resolve() != manager_py.resolve():
                raise InstallError(
                    f"Unexpected file inside prototype directory; refusing cleanup: {item}"
                )

    targets: list[Path] = []
    if manager_py.exists():
        _validate_owned_regular_file(manager_py, "historical manager.py")
        actual_sha = hashlib.sha256(manager_py.read_bytes()).hexdigest()
        if actual_sha != G1_G2_MANAGER_SHA256:
            raise InstallError(
                f"Historical manager.py SHA-256 mismatch ({actual_sha}); refusing cleanup."
            )
        targets.append(manager_py)

    if desktop_file.exists():
        _validate_owned_regular_file(desktop_file, "historical onedrive-manager.desktop")
        actual_desk_sha = hashlib.sha256(desktop_file.read_bytes()).hexdigest()
        if actual_desk_sha != desktop_sha256:
            raise InstallError(
                f"Historical desktop entry SHA-256 mismatch ({actual_desk_sha}); refusing cleanup."
            )
        targets.append(desktop_file)

    errors: list[str] = []
    for target in targets:
        try:
            target.unlink()
        except OSError as exc:
            errors.append(f"{target}: {exc}")

    if proto_dir.is_dir():
        try:
            proto_dir.rmdir()
        except OSError as exc:
            errors.append(f"{proto_dir}: {exc}")

    if errors:
        raise InstallError("Partial prototype cleanup failure: " + "; ".join(errors))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    inst = sub.add_parser("install")
    inst.add_argument("--repo", type=Path, required=True)
    inst.add_argument("--commit", required=True)
    inst.add_argument("--tree", required=True)
    inst.add_argument("--home", type=Path, default=Path.home())

    uninst = sub.add_parser("uninstall")
    uninst.add_argument("--manifest", type=Path, required=True)
    uninst.add_argument("--repo", type=Path, required=True)
    uninst.add_argument("--home", type=Path, default=Path.home())

    r4_cmd = sub.add_parser("cleanup-r4")
    r4_cmd.add_argument("--repo", type=Path, required=True)
    r4_cmd.add_argument("--home", type=Path, default=Path.home())

    g1_cmd = sub.add_parser("cleanup-g1-g2")
    g1_cmd.add_argument("--desktop-sha256", required=True)
    g1_cmd.add_argument("--home", type=Path, default=Path.home())

    args = parser.parse_args(argv)
    if args.command == "install":
        manifest = install_frozen_candidate(args.repo, args.commit, args.tree, args.home)
        print(f"Installed manifest: {manifest}")
        return 0
    if args.command == "uninstall":
        uninstall_frozen_candidate(args.manifest, repo=args.repo, home=args.home)
        print("Uninstalled frozen candidate cleanly.")
        return 0
    if args.command == "cleanup-r4":
        cleanup_legacy_r4(args.repo, args.home)
        print("Removed legacy R4 installation cleanly.")
        return 0
    cleanup_legacy_prototype(args.home, desktop_sha256=args.desktop_sha256)
    print("Removed historical G1-G2 prototype installation cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
