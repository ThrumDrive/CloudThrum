"""Tests for reversible frozen-revision installation, rollback, and legacy cleanup."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "install_g3a_candidate.py"
)
_SPEC = importlib.util.spec_from_file_location("install_g3a_candidate", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_INSTALLER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_INSTALLER)


def _git_commit_src(repo: Path, init_body: str, message: str) -> tuple[str, str]:
    (repo / "src" / "cloudthrum").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "cloudthrum" / "__init__.py").write_text(init_body, encoding="utf-8")
    if not (repo / ".git").exists():
        subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", "src"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            message,
        ],
        check=True,
        capture_output=True,
    )
    commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    tree = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return commit, tree


class FrozenInstallerTests(unittest.TestCase):
    def _init_temp_repo(self, repo: Path) -> tuple[str, str]:
        return _git_commit_src(repo, '__version__ = "0.1.0a1"\n', "Init")

    def test_install_verifies_commit_and_tree_and_rolls_back_via_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            home = base / "home"
            home.mkdir()
            commit, tree = self._init_temp_repo(repo)

            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.install_frozen_candidate(repo, commit, "0" * 40, home)

            manifest_path = _INSTALLER.install_frozen_candidate(repo, commit, tree, home)
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            launcher = Path(manifest["launcher"])
            desktop = Path(manifest["desktop_file"])
            version_dir = Path(manifest["version_dir"])
            self.assertTrue(launcher.is_file())
            self.assertTrue(desktop.is_file())
            self.assertIn(
                f'export PYTHONPATH="{version_dir / "src"}"',
                launcher.read_text("utf-8"),
            )

            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.install_frozen_candidate(repo, commit, tree, home)

            unrelated = version_dir.parent / "keep-me.txt"
            unrelated.write_text("do not delete", encoding="utf-8")

            _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertFalse(version_dir.exists())
            self.assertFalse(launcher.exists())
            self.assertFalse(desktop.exists())
            self.assertTrue(unrelated.is_file())

    def test_installer_sets_no_bytecode_and_rejects_modified_or_unexpected_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            home = base / "home"
            home.mkdir()
            commit, tree = self._init_temp_repo(repo)

            manifest_path = _INSTALLER.install_frozen_candidate(repo, commit, tree, home)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            launcher_text = Path(manifest["launcher"]).read_text(encoding="utf-8")
            self.assertIn("PYTHONDONTWRITEBYTECODE=1", launcher_text)
            self.assertIn("python3 -B", launcher_text)

            version_dir = Path(manifest["version_dir"])
            extra = version_dir / "unexpected.txt"
            extra.write_text("user data", encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertTrue(extra.is_file())
            extra.unlink()

            init_file = version_dir / "src" / "cloudthrum" / "__init__.py"
            init_file.write_text('__version__ = "tampered"\n', encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertTrue(init_file.is_file())

            home2 = base / "home2"
            home2.mkdir()
            manifest2 = _INSTALLER.install_frozen_candidate(repo, commit, tree, home2)
            vdir2 = Path(json.loads(manifest2.read_text(encoding="utf-8"))["version_dir"])
            pycache = vdir2 / "src" / "cloudthrum" / "__pycache__"
            pycache.mkdir()
            (pycache / "__init__.cpython-313.pyc").write_bytes(b"\x00\x01")
            _INSTALLER.uninstall_frozen_candidate(manifest2, repo=repo, home=home2)
            self.assertFalse(vdir2.exists())

    def test_rollback_rejects_substitution_missing_hashes_bad_identity_and_recovers_partial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            home = base / "home"
            home.mkdir()
            commit, tree = self._init_temp_repo(repo)

            sentinel = home / "unrelated-sentinel.txt"
            sentinel.write_text("do-not-touch", encoding="utf-8")

            manifest_path = _INSTALLER.install_frozen_candidate(repo, commit, tree, home)
            orig_manifest_text = manifest_path.read_text(encoding="utf-8")
            orig_manifest = json.loads(orig_manifest_text)

            tampered = dict(orig_manifest)
            tampered["launcher"] = str(sentinel)
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")
            self.assertTrue(Path(orig_manifest["launcher"]).is_file())

            tampered2 = dict(orig_manifest)
            tampered2.pop("desktop_sha256")
            manifest_path.write_text(json.dumps(tampered2), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")

            tampered3 = dict(orig_manifest)
            tampered3["tag"] = "g3-a-0000000-0000000"
            manifest_path.write_text(json.dumps(tampered3), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")

            manifest_path.write_text(orig_manifest_text, encoding="utf-8")
            real_unlink = Path.unlink
            desktop_path = Path(orig_manifest["desktop_file"])

            def _flaky_unlink(self_path: Path, *args, **kwargs) -> None:
                if self_path == desktop_path:
                    raise OSError("simulated transient unlink error")
                real_unlink(self_path, *args, **kwargs)

            with patch.object(Path, "unlink", _flaky_unlink):
                with self.assertRaises(_INSTALLER.InstallError) as ctx:
                    _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
                self.assertIn("manifest preserved", str(ctx.exception))

            self.assertTrue(manifest_path.is_file())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")

            _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertFalse(Path(orig_manifest["version_dir"]).exists())
            self.assertFalse(desktop_path.exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")

    def test_ancestor_symlink_foreign_root_inventory_tampering_and_dir_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            home = base / "home"
            home.mkdir()
            commit, tree = self._init_temp_repo(repo)

            sym_home = base / "sym_home"
            sym_home.mkdir()
            real_bin = base / "real_bin"
            real_bin.mkdir()
            (sym_home / ".local").mkdir()
            (sym_home / ".local" / "bin").symlink_to(real_bin)
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.install_frozen_candidate(repo, commit, tree, sym_home)

            manifest_path = _INSTALLER.install_frozen_candidate(repo, commit, tree, home)
            other_home = base / "other_home"
            other_home.mkdir()
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=other_home)
            self.assertTrue(manifest_path.is_file())

            orig_text = manifest_path.read_text(encoding="utf-8")
            tampered = json.loads(orig_text)
            tampered["files"].pop("src/cloudthrum/__init__.py")
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)

            manifest_path.write_text(orig_text, encoding="utf-8")
            real_rmdir = Path.rmdir
            src_dir = Path(tampered["version_dir"]) / "src"

            def _flaky_rmdir(self_path: Path) -> None:
                if self_path.resolve() == src_dir.resolve():
                    raise OSError("simulated busy directory")
                real_rmdir(self_path)

            with patch.object(Path, "rmdir", _flaky_rmdir):
                with self.assertRaises(_INSTALLER.InstallError) as ctx:
                    _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
                self.assertIn("manifest preserved", str(ctx.exception))

            self.assertTrue(manifest_path.is_file())
            _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertFalse(Path(tampered["version_dir"]).exists())

    def test_legacy_r4_and_prototype_cleanup_preserves_active_and_sentinel_files(self) -> None:
        source_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "synthetic-repo"
            home = base / "home"
            home.mkdir()

            # Synthetic legacy commit + active successor commit (no enclosing .git needed).
            legacy_commit, legacy_tree = _git_commit_src(
                repo, '__version__ = "0.1.0-legacy"\n', "Legacy R4-style"
            )
            active_commit, active_tree = _git_commit_src(
                repo, '__version__ = "0.1.0-active"\n', "Active R6-style"
            )

            active_manifest = _INSTALLER.install_frozen_candidate(
                repo, active_commit, active_tree, home
            )

            sentinel = home / ".config" / "onedrive-personal" / "config"
            sentinel.parent.mkdir(parents=True)
            sentinel.write_text("sync_dir = ~/OneDrive-Personal\n", encoding="utf-8")

            leg_tag, leg_vdir, leg_launcher, leg_desktop = _INSTALLER._derive_install_paths(
                home, legacy_commit, legacy_tree
            )
            leg_vdir.mkdir(parents=True)
            subprocess.run(
                f'git -C "{repo}" archive --format=tar {legacy_commit} src | tar -xf - -C "{leg_vdir}"',
                shell=True,
                check=True,
            )
            leg_src_hashes = _INSTALLER._reconstruct_frozen_src_hashes(
                repo, legacy_commit, legacy_tree
            )
            (leg_vdir / "install-manifest.json").write_text(
                json.dumps(
                    {
                        "commit": legacy_commit,
                        "tree": legacy_tree,
                        "version_dir": str(leg_vdir),
                        "launcher": str(leg_launcher),
                        "desktop_file": str(leg_desktop),
                        "files": leg_src_hashes,
                    }
                ),
                encoding="utf-8",
            )
            exp_launcher, exp_desktop = _INSTALLER._expected_launcher_and_desktop(
                leg_tag, leg_vdir, leg_launcher, legacy_r4=True
            )
            leg_launcher.parent.mkdir(parents=True, exist_ok=True)
            leg_launcher.write_bytes(exp_launcher)
            leg_desktop.parent.mkdir(parents=True, exist_ok=True)
            leg_desktop.write_bytes(exp_desktop)

            pycache = leg_vdir / "src" / "cloudthrum" / "__pycache__"
            pycache.mkdir()
            (pycache / "__init__.cpython-313.pyc").write_bytes(b"\x00\x01")

            # Tampered legacy launcher must refuse cleanup without deleting.
            leg_launcher.write_bytes(b"tampered")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER._cleanup_legacy_candidate(
                    repo, legacy_commit, legacy_tree, home
                )
            self.assertTrue(leg_vdir.exists())
            leg_launcher.write_bytes(exp_launcher)

            _INSTALLER._cleanup_legacy_candidate(repo, legacy_commit, legacy_tree, home)
            self.assertFalse(leg_vdir.exists())
            self.assertFalse(leg_launcher.exists())
            self.assertFalse(leg_desktop.exists())

            # Historical G1-G2 prototype installation with exact SHA-256 verification.
            proto_dir = home / ".local" / "share" / "onedrive-manager"
            proto_dir.mkdir(parents=True)
            proto_mgr = proto_dir / "manager.py"
            proto_mgr.write_bytes(
                (source_root / "qualification" / "g1-g2" / "manager.py").read_bytes()
            )
            proto_desk = home / ".local" / "share" / "applications" / "onedrive-manager.desktop"
            proto_desk.write_bytes(b"[Desktop Entry]\nName=Synthetic G1-G2\n")
            desk_sha = hashlib.sha256(proto_desk.read_bytes()).hexdigest()

            # Wrong desktop SHA-256 must refuse cleanup.
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.cleanup_legacy_prototype(home, desktop_sha256="0" * 64)
            self.assertTrue(proto_mgr.is_file())
            self.assertTrue(proto_desk.is_file())

            _INSTALLER.cleanup_legacy_prototype(home, desktop_sha256=desk_sha)
            self.assertFalse(proto_dir.exists())
            self.assertFalse(proto_desk.exists())

            self.assertTrue(active_manifest.is_file())
            self.assertEqual(
                sentinel.read_text(encoding="utf-8"),
                "sync_dir = ~/OneDrive-Personal\n",
            )

    def test_final_directory_rmdir_failure_recovery_and_special_file_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            home = base / "home"
            home.mkdir()
            commit, tree = self._init_temp_repo(repo)

            # Reject special file (FIFO), unexpected directory, and unverified .pyc.
            manifest_path = _INSTALLER.install_frozen_candidate(repo, commit, tree, home)
            vdir = Path(json.loads(manifest_path.read_text("utf-8"))["version_dir"])

            fifo_path = vdir / "pipe.fifo"
            os.mkfifo(fifo_path)
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            fifo_path.unlink()

            extra_dir = vdir / "extra_dir"
            extra_dir.mkdir()
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            extra_dir.rmdir()

            pycache = vdir / "src" / "cloudthrum" / "__pycache__"
            pycache.mkdir()
            bad_pyc = pycache / "unverified_module.cpython-313.pyc"
            bad_pyc.write_bytes(b"\x00\x01")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            bad_pyc.unlink()
            pycache.rmdir()

            # Simulate final version_dir rmdir failure -> recovery receipt preserves recovery.
            real_rmdir = Path.rmdir

            def _fail_final_rmdir(self_path: Path) -> None:
                if self_path.resolve() == vdir.resolve():
                    raise OSError("simulated final rmdir EBUSY")
                real_rmdir(self_path)

            with patch.object(Path, "rmdir", _fail_final_rmdir):
                with self.assertRaises(_INSTALLER.InstallError) as ctx:
                    _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
                self.assertIn("recovery receipt preserved", str(ctx.exception))

            receipt = _INSTALLER._receipt_path_for(vdir.resolve())
            self.assertTrue(receipt.is_file())
            self.assertTrue(vdir.is_dir())

            # Re-running uninstall completes final empty-dir removal and removes receipt.
            _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertFalse(vdir.exists())
            self.assertFalse(receipt.exists())

    def test_receipt_safety_blocks_overwrite_hardlink_fifo_bad_identity_and_remaining_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            home = base / "home"
            home.mkdir()
            commit, tree = self._init_temp_repo(repo)

            # 1. Explicit home-root enforcement (default Path.home() rejects temp_home manifest).
            manifest_path = _INSTALLER.install_frozen_candidate(repo, commit, tree, home)
            vdir = Path(json.loads(manifest_path.read_text("utf-8"))["version_dir"])
            receipt = _INSTALLER._receipt_path_for(vdir.resolve())
            if home.resolve() != Path.home().resolve():
                with self.assertRaises(_INSTALLER.InstallError):
                    _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo)
                self.assertTrue(manifest_path.is_file())

            # 2. Pre-existing receipt must never be blindly overwritten.
            receipt.write_text("existing-receipt", encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertEqual(receipt.read_text("utf-8"), "existing-receipt")
            self.assertTrue(manifest_path.is_file())
            receipt.unlink()

            # Simulate interrupted final rmdir so receipt exists for recovery tests.
            real_rmdir = Path.rmdir

            def _fail_final_rmdir(self_path: Path) -> None:
                if self_path.resolve() == vdir.resolve():
                    raise OSError("simulated final rmdir EBUSY")
                real_rmdir(self_path)

            with patch.object(Path, "rmdir", _fail_final_rmdir):
                with self.assertRaises(_INSTALLER.InstallError):
                    _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)

            valid_receipt_text = receipt.read_text("utf-8")

            # 3. Hardlinked receipt must be rejected.
            hardlink_alias = base / "receipt.alias"
            os.link(receipt, hardlink_alias)
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            hardlink_alias.unlink()
            self.assertTrue(vdir.is_dir())

            # 4. Nonregular (FIFO) receipt must be rejected.
            receipt.unlink()
            os.mkfifo(receipt)
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            receipt.unlink()

            # 5. Foreign/invalid Git identity in receipt must be rejected.
            bad_receipt = json.loads(valid_receipt_text)
            bad_receipt["commit"] = "0" * 40
            receipt.write_text(json.dumps(bad_receipt), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)

            # 6. Remaining launcher artifact must block receipt recovery.
            receipt.write_text(valid_receipt_text, encoding="utf-8")
            _, _, expected_launcher, _ = _INSTALLER._derive_install_paths(home, commit, tree)
            expected_launcher.write_text("stray", encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            expected_launcher.unlink()

            # 7. Clean recovery succeeds once artifacts are gone.
            _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)
            self.assertFalse(vdir.exists())
            self.assertFalse(receipt.exists())


if __name__ == "__main__":
    unittest.main()
