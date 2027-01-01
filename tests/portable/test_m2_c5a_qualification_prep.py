"""M2-C5-A portable tests for loopback probe and read-only sync_list snapshot."""

from __future__ import annotations

import os
import tempfile
import unittest
import urllib.request
from pathlib import Path

from cloudthrum.app import read_sync_list_snapshot, run_loopback_probe


class M2C5AQualificationPrepTests(unittest.TestCase):
    def test_run_loopback_probe_pass_and_hold_on_browser_failure(self) -> None:
        opened: list[str] = []

        def _opener(url: str) -> bool:
            opened.append(url)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)
            return True

        ok, msg = run_loopback_probe(url_opener=_opener, timeout_seconds=5.0)
        self.assertTrue(ok)
        self.assertIn("PASS", msg)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].startswith("http://127.0.0.1:"))

        ok_fail, msg_fail = run_loopback_probe(url_opener=lambda _u: False, timeout_seconds=1.0)
        self.assertFalse(ok_fail)
        self.assertIn("HOLD", msg_fail)

    def test_read_sync_list_snapshot_readonly_and_rejects_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            sl = cfg / "sync_list"
            sl.write_text("# comment\n/Documents\n\n/Photos/2026\n", encoding="utf-8")
            rules = read_sync_list_snapshot(cfg)
            self.assertEqual(rules, ("/Documents", "/Photos/2026"))

            # Symlink sync_list must be rejected safely.
            target = cfg / "target"
            target.write_text("/Secret\n", encoding="utf-8")
            sl.unlink()
            os.symlink(target, sl)
            self.assertEqual(read_sync_list_snapshot(cfg), ())


if __name__ == "__main__":
    unittest.main()
