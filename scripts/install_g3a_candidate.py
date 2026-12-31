#!/usr/bin/env python3
"""Reversible user-local installer for an exact frozen CloudThrum git revision."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path


class InstallError(RuntimeError):
    """Raised when frozen-revision verification or installation fails."""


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
        f'export PYTHONPATH="{version_dir / "src"}"\n'
        'exec python3 -m cloudthrum.app "$@"\n',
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
        "version_dir": str(version_dir),
        "launcher": str(launcher),
        "desktop_file": str(desktop_file),
        "uid": os.getuid() if hasattr(os, "getuid") else None,
        "files": extracted_files,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    os.chmod(manifest_path, 0o644)
    return manifest_path


def uninstall_frozen_candidate(manifest_path: Path) -> None:
    """Remove only exact paths recorded in `install-manifest.json` (no wildcards)."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_uid = manifest.get("uid")
    if expected_uid is not None and hasattr(os, "getuid") and expected_uid != os.getuid():
        raise InstallError("Manifest UID does not match current user.")

    version_dir = Path(manifest["version_dir"]).resolve()
    for key in ("launcher", "desktop_file"):
        target = Path(manifest[key])
        if target.is_symlink() or target.is_file():
            target.unlink()

    for rel in manifest.get("files", {}):
        file_path = (version_dir / rel).resolve()
        if version_dir not in file_path.parents:
            raise InstallError(f"Refusing path outside version_dir: {file_path}")
        if file_path.is_file():
            file_path.unlink()

    if manifest_path.is_file():
        manifest_path.unlink()

    # Remove empty directories bottom-up within version_dir only.
    for root, dirs, _files in os.walk(version_dir, topdown=False):
        for d in dirs:
            dp = Path(root) / d
            if dp.is_dir():
                dp.rmdir()
    if version_dir.is_dir():
        version_dir.rmdir()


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
