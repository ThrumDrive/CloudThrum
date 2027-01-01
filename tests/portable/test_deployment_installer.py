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


if __name__ == "__main__":
    unittest.main()
