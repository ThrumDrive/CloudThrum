#!/usr/bin/env python3
"""Reversible user-local installer for an exact frozen CloudThrum git revision."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path

_TAG_RE = re.compile(r"^g3-a-[0-9a-f]{7}-[0-9a-f]{7}$")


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


def _ensure_not_exists(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise InstallError(f"Refusing to overwrite existing path: {path}")


def _validate_owned_regular_file(path: Path, label: str) -> None:
    if path.is_symlink():
        raise InstallError(f"Refusing symlink {label}: {path}")
    if not path.is_file():
        raise InstallError(f"Expected regular {label} does not exist: {path}")
    st = os.lstat(path)
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise InstallError(f"{label} UID does not match current user: {path}")


def install_frozen_candidate(
    repo: Path,
    commit: str,
    tree: str,
    home: Path,
) -> Path:
    """Verify commit and tree, extract via git archive, and write manifest + launcher."""
    actual_commit = _git_rev_parse(repo, f"{commit}^{{commit}}")
    if actual_commit != commit:
        raise InstallError(f"Commit mismatch: expected {commit}, got {actual_commit}")

    actual_tree = _git_rev_parse(repo, f"{commit}^{{tree}}")
    if actual_tree != tree:
        raise InstallError(f"Tree mismatch: expected {tree}, got {actual_tree}")

    tag = f"g3-a-{commit[:7]}-{tree[:7]}"
    version_dir = home / ".local" / "share" / "cloudthrum" / "versions" / tag
    launcher = home / ".local" / "bin" / f"cloudthrum-{tag}"
    desktop_file = home / ".local" / "share" / "applications" / f"cloudthrum-{tag}.desktop"

    for target in (version_dir, launcher, desktop_file):
        _ensure_not_exists(target)

    archive_proc = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", commit, "src"],
        capture_output=True,
        check=False,
    )
    if archive_proc.returncode != 0:
        raise InstallError(f"git archive failed: {archive_proc.stderr.decode('utf-8', 'replace')}")

    version_dir.mkdir(mode=0o755, parents=True, exist_ok=False)
    launcher.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    desktop_file.parent.mkdir(mode=0o755, parents=True, exist_ok=True)

    extracted_files: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(archive_proc.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise InstallError(f"Refusing link member in archive: {member.name}")
            if Path(member.name).is_absolute() or ".." in Path(member.name).parts:
                raise InstallError(f"Unsafe archive member path: {member.name}")
        tf.extractall(path=version_dir, filter="data")

    for file_path in sorted(version_dir.rglob("*")):
        if file_path.is_file():
            rel = str(file_path.relative_to(version_dir))
            extracted_files[rel] = hashlib.sha256(file_path.read_bytes()).hexdigest()

    launcher.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "export PYTHONDONTWRITEBYTECODE=1\n"
        f'export PYTHONPATH="{version_dir / "src"}"\n'
        'exec python3 -B -m cloudthrum.app "$@"\n',
        encoding="utf-8",
    )
    os.chmod(launcher, 0o755)

    desktop_file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name=CloudThrum ({tag})\n"
        "Comment=Graphical OneDrive monitor (frozen candidate)\n"
        f"Exec={launcher}\n"
        "Terminal=false\n"
        "Categories=Utility;Network;\n"
        "StartupNotify=true\n",
        encoding="utf-8",
    )
    os.chmod(desktop_file, 0o644)

    manifest_path = version_dir / "install-manifest.json"
    manifest = {
        "commit": commit,
        "tree": tree,
        "tag": tag,
        "version_dir": str(version_dir),
        "launcher": str(launcher),
        "launcher_sha256": hashlib.sha256(launcher.read_bytes()).hexdigest(),
        "desktop_file": str(desktop_file),
        "desktop_sha256": hashlib.sha256(desktop_file.read_bytes()).hexdigest(),
        "uid": os.getuid() if hasattr(os, "getuid") else None,
        "files": extracted_files,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    os.chmod(manifest_path, 0o644)
    return manifest_path


def uninstall_frozen_candidate(manifest_path: Path) -> None:
    """Verify manifest integrity and remove only exact candidate-owned paths."""
    _validate_owned_regular_file(manifest_path, "manifest")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    expected_uid = manifest.get("uid")
    if expected_uid is not None and hasattr(os, "getuid") and expected_uid != os.getuid():
        raise InstallError("Manifest UID does not match current user.")

    tag = manifest.get("tag", "")
    if not _TAG_RE.match(tag):
        raise InstallError(f"Invalid manifest tag: {tag!r}")

    version_dir = Path(manifest["version_dir"])
    if version_dir.is_symlink() or not version_dir.is_dir():
        raise InstallError(f"Invalid version_dir: {version_dir}")
    version_dir_resolved = version_dir.resolve()
    if manifest_path.resolve().parent != version_dir_resolved:
        raise InstallError("Manifest is not located inside its declared version_dir.")
    if version_dir_resolved.name != tag:
        raise InstallError("version_dir name does not match manifest tag.")

    launcher = Path(manifest["launcher"])
    desktop_file = Path(manifest["desktop_file"])
    for path, hash_key, label in (
        (launcher, "launcher_sha256", "launcher"),
        (desktop_file, "desktop_sha256", "desktop file"),
    ):
        _validate_owned_regular_file(path, label)
        expected_hash = manifest.get(hash_key)
        if expected_hash and hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash:
            raise InstallError(f"Modified {label} detected; refusing rollback: {path}")

    recorded_files: dict[str, str] = manifest.get("files", {})
    verified_paths: list[Path] = []
    for rel, expected_sha in recorded_files.items():
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise InstallError(f"Unsafe manifest relative path: {rel}")
        candidate = (version_dir_resolved / rel).resolve()
        if version_dir_resolved not in candidate.parents:
            raise InstallError(f"Refusing path outside version_dir: {candidate}")
        _validate_owned_regular_file(candidate, f"installed file {rel}")
        if hashlib.sha256(candidate.read_bytes()).hexdigest() != expected_sha:
            raise InstallError(f"Modified installed file detected; refusing rollback: {candidate}")
        verified_paths.append(candidate)

    # Reject unexpected non-bytecode files inside version_dir.
    src_root = version_dir_resolved / "src"
    bytecode_files: list[Path] = []
    expected_set = {p for p in verified_paths} | {manifest_path.resolve()}
    for item in version_dir_resolved.rglob("*"):
        if item.is_symlink():
            raise InstallError(f"Refusing unexpected symlink inside version_dir: {item}")
        if item.is_file():
            resolved = item.resolve()
            if resolved in expected_set:
                continue
            if (
                src_root in resolved.parents
                and resolved.parent.name == "__pycache__"
                and resolved.suffix == ".pyc"
            ):
                bytecode_files.append(resolved)
                continue
            raise InstallError(f"Unexpected file inside version_dir; refusing rollback: {item}")

    errors: list[str] = []
    for target in (launcher, desktop_file, *verified_paths, *bytecode_files, manifest_path):
        try:
            target.unlink()
        except OSError as exc:
            errors.append(f"{target}: {exc}")

    for root, dirs, _files in os.walk(version_dir_resolved, topdown=False):
        for d in dirs:
            dp = Path(root) / d
            if dp.is_dir():
                try:
                    dp.rmdir()
                except OSError as exc:
                    errors.append(f"{dp}: {exc}")

    if version_dir_resolved.is_dir():
        try:
            version_dir_resolved.rmdir()
        except OSError as exc:
            errors.append(f"{version_dir_resolved}: {exc}")

    if errors:
        raise InstallError("Partial rollback failure: " + "; ".join(errors))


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

    args = parser.parse_args(argv)
    if args.command == "install":
        manifest = install_frozen_candidate(args.repo, args.commit, args.tree, args.home)
        print(f"Installed manifest: {manifest}")
        return 0
    uninstall_frozen_candidate(args.manifest)
    print("Uninstalled frozen candidate cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
