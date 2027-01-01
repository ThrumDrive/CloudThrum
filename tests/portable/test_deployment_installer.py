"""Tests for reversible frozen-revision installation and manifest rollback."""

from __future__ import annotations

import importlib.util
import json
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


class FrozenInstallerTests(unittest.TestCase):
    def _init_temp_repo(self, repo: Path) -> tuple[str, str]:
        (repo / "src" / "cloudthrum").mkdir(parents=True)
        (repo / "src" / "cloudthrum" / "__init__.py").write_text(
            '__version__ = "0.1.0a1"\n', encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "add", "src"], check=True, capture_output=True
        )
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
                "Init",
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

    def test_install_verifies_commit_and_tree_and_rolls_back_via_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            home = base / "home"
            home.mkdir()
            commit, tree = self._init_temp_repo(repo)

            # Wrong tree hash must be rejected before archive/install.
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
            self.assertIn(f'export PYTHONPATH="{version_dir / "src"}"', launcher.read_text("utf-8"))

            # Refuses overwrite on repeat install.
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.install_frozen_candidate(repo, commit, tree, home)

            # Unrelated file in versions/ must survive manifest-driven rollback.
            unrelated = version_dir.parent / "keep-me.txt"
            unrelated.write_text("do not delete", encoding="utf-8")

            _INSTALLER.uninstall_frozen_candidate(manifest_path)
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
            # Unexpected non-bytecode file inside version_dir must block rollback.
            extra = version_dir / "unexpected.txt"
            extra.write_text("user data", encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path)
            self.assertTrue(extra.is_file())
            extra.unlink()

            # Modified installed file must block rollback without deleting it.
            init_file = version_dir / "src" / "cloudthrum" / "__init__.py"
            init_file.write_text('__version__ = "tampered"\n', encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path)
            self.assertTrue(init_file.is_file())

            # Runtime __pycache__/*.pyc inside src is cleaned cleanly once files match.
            # Re-test on a clean install with synthetic __pycache__.
            home2 = base / "home2"
            home2.mkdir()
            manifest2 = _INSTALLER.install_frozen_candidate(repo, commit, tree, home2)
            vdir2 = Path(json.loads(manifest2.read_text(encoding="utf-8"))["version_dir"])
            pycache = vdir2 / "src" / "cloudthrum" / "__pycache__"
            pycache.mkdir()
            (pycache / "__init__.cpython-313.pyc").write_bytes(b"\x00\x01")
            _INSTALLER.uninstall_frozen_candidate(manifest2)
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

            # 1. Path substitution in manifest must be rejected before any unlink.
            tampered = dict(orig_manifest)
            tampered["launcher"] = str(sentinel)
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, home=home)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")
            self.assertTrue(Path(orig_manifest["launcher"]).is_file())

            # 2. Missing mandatory hash must be rejected.
            tampered2 = dict(orig_manifest)
            tampered2.pop("desktop_sha256")
            manifest_path.write_text(json.dumps(tampered2), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, home=home)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")

            # 3. Inconsistent candidate identity (tag vs commit/tree) must be rejected.
            tampered3 = dict(orig_manifest)
            tampered3["tag"] = "g3-a-0000000-0000000"
            manifest_path.write_text(json.dumps(tampered3), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, home=home)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")

            # Restore valid manifest and simulate interrupted partial rollback.
            manifest_path.write_text(orig_manifest_text, encoding="utf-8")
            real_unlink = Path.unlink
            desktop_path = Path(orig_manifest["desktop_file"])

            def _flaky_unlink(self_path: Path, *args, **kwargs) -> None:
                if self_path == desktop_path:
                    raise OSError("simulated transient unlink error")
                real_unlink(self_path, *args, **kwargs)

            with patch.object(Path, "unlink", _flaky_unlink):
                with self.assertRaises(_INSTALLER.InstallError) as ctx:
                    _INSTALLER.uninstall_frozen_candidate(manifest_path, home=home)
                self.assertIn("manifest preserved", str(ctx.exception))

            # Manifest must still exist for recovery, and sentinel is untouched.
            self.assertTrue(manifest_path.is_file())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-touch")

            # Repeating rollback completes cleanly.
            _INSTALLER.uninstall_frozen_candidate(manifest_path, home=home)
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

            # 1. Ancestor symlink substitution blocks install.
            sym_home = base / "sym_home"
            sym_home.mkdir()
            real_bin = base / "real_bin"
            real_bin.mkdir()
            (sym_home / ".local").mkdir()
            (sym_home / ".local" / "bin").symlink_to(real_bin)
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.install_frozen_candidate(repo, commit, tree, sym_home)

            # 2. Foreign installation root blocks rollback.
            manifest_path = _INSTALLER.install_frozen_candidate(repo, commit, tree, home)
            other_home = base / "other_home"
            other_home.mkdir()
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=other_home)
            self.assertTrue(manifest_path.is_file())

            # 3. Manifest inventory manipulation detected against frozen git source.
            orig_text = manifest_path.read_text(encoding="utf-8")
            tampered = json.loads(orig_text)
            tampered["files"].pop("src/cloudthrum/__init__.py")
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.uninstall_frozen_candidate(manifest_path, repo=repo, home=home)

            # 4. Interrupted directory cleanup preserves manifest and recovers cleanly.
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
        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)

            # Install synthetic active R6 candidate (HEAD) that must remain untouched.
            r6_commit = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            r6_tree = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "HEAD^{tree}"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            r6_manifest = _INSTALLER.install_frozen_candidate(repo_root, r6_commit, r6_tree, home)

            # Unrelated sentinel config/data that must remain untouched.
            sentinel = home / ".config" / "onedrive-personal" / "config"
            sentinel.parent.mkdir(parents=True)
            sentinel.write_text("sync_dir = ~/OneDrive-Personal\n", encoding="utf-8")

            # Construct synthetic legacy R4 installation with legacy manifest + __pycache__.
            r4_tag, r4_vdir, r4_launcher, r4_desktop = _INSTALLER._derive_install_paths(
                home, _INSTALLER.R4_COMMIT, _INSTALLER.R4_TREE
            )
            r4_vdir.mkdir(parents=True)
            subprocess.run(
                f'git -C "{repo_root}" archive --format=tar {_INSTALLER.R4_COMMIT} src | tar -xf - -C "{r4_vdir}"',
                shell=True,
                check=True,
            )
            r4_src_hashes = _INSTALLER._reconstruct_frozen_src_hashes(
                repo_root, _INSTALLER.R4_COMMIT, _INSTALLER.R4_TREE
            )
            (r4_vdir / "install-manifest.json").write_text(
                json.dumps(
                    {
                        "commit": _INSTALLER.R4_COMMIT,
                        "tree": _INSTALLER.R4_TREE,
                        "version_dir": str(r4_vdir),
                        "launcher": str(r4_launcher),
                        "desktop_file": str(r4_desktop),
                        "files": r4_src_hashes,
                    }
                ),
                encoding="utf-8",
            )
            r4_launcher.parent.mkdir(parents=True, exist_ok=True)
            r4_launcher.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'export PYTHONPATH="{r4_vdir / "src"}"\n'
                'exec python3 -m cloudthrum.app "$@"\n',
                encoding="utf-8",
            )
            r4_desktop.parent.mkdir(parents=True, exist_ok=True)
            r4_desktop.write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                f"Name=CloudThrum ({r4_tag})\n"
                "Comment=Graphical OneDrive monitor (frozen candidate)\n"
                f"Exec={r4_launcher}\n"
                "Terminal=false\n"
                "Categories=Utility;Network;\n"
                "StartupNotify=true\n",
                encoding="utf-8",
            )
            pycache = r4_vdir / "src" / "cloudthrum" / "__pycache__"
            pycache.mkdir()
            (pycache / "__init__.cpython-313.pyc").write_bytes(b"\x00\x01")

            # Tampered R4 launcher must refuse cleanup without deleting.
            orig_launcher = r4_launcher.read_text(encoding="utf-8")
            r4_launcher.write_text("tampered", encoding="utf-8")
            with self.assertRaises(_INSTALLER.InstallError):
                _INSTALLER.cleanup_legacy_r4(repo_root, home)
            self.assertTrue(r4_vdir.exists())
            r4_launcher.write_text(orig_launcher, encoding="utf-8")

            # Clean R4 removal succeeds and cleans legacy bytecode.
            _INSTALLER.cleanup_legacy_r4(repo_root, home)
            self.assertFalse(r4_vdir.exists())
            self.assertFalse(r4_launcher.exists())
            self.assertFalse(r4_desktop.exists())

            # Construct synthetic historical G1-G2 prototype installation.
            proto_dir = home / ".local" / "share" / "onedrive-manager"
            proto_dir.mkdir(parents=True)
            proto_mgr = proto_dir / "manager.py"
            proto_mgr.write_bytes(
                (repo_root / "qualification" / "g1-g2" / "manager.py").read_bytes()
            )
            proto_desk = home / ".local" / "share" / "applications" / "onedrive-manager.desktop"
            proto_desk.write_text(
                f"[Desktop Entry]\nName=OneDrive Manager\nExec=python3 {proto_mgr}\n",
                encoding="utf-8",
            )

            _INSTALLER.cleanup_legacy_prototype(home)
            self.assertFalse(proto_dir.exists())
            self.assertFalse(proto_desk.exists())

            # Active R6 candidate and unrelated sentinel remain completely intact.
            self.assertTrue(r6_manifest.is_file())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "sync_dir = ~/OneDrive-Personal\n")


if __name__ == "__main__":
    unittest.main()
