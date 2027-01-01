"""Verify historical G1-G2 prototype remains byte-for-byte intact."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path


class HistoricalIntegrityTests(unittest.TestCase):
    def test_g1_g2_sha256_matches_recorded_checksum(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        sums_file = repo_root / "qualification" / "g1-g2" / "SHA256SUMS"
        content = sums_file.read_text(encoding="utf-8").strip().splitlines()
        self.assertGreaterEqual(len(content), 1)

        for line in content:
            expected_hash, rel_path = line.split(None, 1)
            target = (repo_root / rel_path.strip()).resolve()
            if not target.exists():
                target = (sums_file.parent / rel_path.strip()).resolve()
            actual_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            self.assertEqual(actual_hash, expected_hash)


if __name__ == "__main__":
    unittest.main()
