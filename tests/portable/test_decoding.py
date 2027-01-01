"""Tests for incremental UTF-8 decoding and bounded line records."""

from __future__ import annotations

import unittest

from cloudthrum.core.decoding import IncrementalLineDecoder


class IncrementalLineDecoderTests(unittest.TestCase):
    def test_partial_utf8_and_partial_lines_buffered_until_newline_or_flush(self) -> None:
        decoder = IncrementalLineDecoder()
        # Euro sign (€) is 3 bytes: E2 82 AC
        self.assertEqual(decoder.feed(b"Price: \xe2\x82"), [])
        self.assertEqual(decoder.feed(b"\xac 10\r\nNext"), ["Price: € 10"])
        self.assertEqual(decoder.flush(), ["Next"])

    def test_invalid_utf8_replaced_without_crashing(self) -> None:
        decoder = IncrementalLineDecoder()
        lines = decoder.feed(b"bad:\xff\xfe:end\n")
        self.assertEqual(len(lines), 1)
        self.assertIn("\ufffd", lines[0])
        self.assertTrue(lines[0].startswith("bad:"))
        self.assertTrue(lines[0].endswith(":end"))

    def test_unbounded_line_is_split_at_max_line_bytes(self) -> None:
        decoder = IncrementalLineDecoder(max_line_bytes=8)
        lines = decoder.feed(b"1234567890")
        self.assertEqual(lines, ["12345678"])
        self.assertEqual(decoder.flush(), ["90"])

    def test_oversized_complete_and_partial_lines_mark_all_segments_truncated(self) -> None:
        decoder = IncrementalLineDecoder(max_line_bytes=8)
        records = decoder.feed_records(b"abcdefghij\nnormal\n")
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0].text, "abcdefgh")
        self.assertTrue(records[0].truncated)
        self.assertEqual(records[1].text, "ij")
        self.assertTrue(records[1].truncated)
        self.assertEqual(records[2].text, "normal")
        self.assertFalse(records[2].truncated)

    def test_huge_chunk_is_bounded_and_flushed_cleanly(self) -> None:
        decoder = IncrementalLineDecoder(max_line_bytes=64)
        records = decoder.feed_records(b"x" * 1000)
        records.extend(decoder.flush_records())
        self.assertTrue(all(len(rec.text.encode("utf-8")) <= 64 for rec in records))
        self.assertTrue(all(rec.truncated for rec in records))
        self.assertEqual("".join(rec.text for rec in records), "x" * 1000)

    def test_utf8_byte_budget_enforced_for_multibyte_and_replacement_chars(self) -> None:
        decoder = IncrementalLineDecoder(max_line_bytes=10)
        # 4-byte emoji repeated + invalid UTF-8 replacement (\ufffd = 3 bytes).
        payload = ("😀" * 5).encode("utf-8") + b"\xff\xff\xff\n"
        records = decoder.feed_records(payload)
        records.extend(decoder.flush_records())
        self.assertGreaterEqual(len(records), 2)
        for rec in records:
            self.assertLessEqual(len(rec.text.encode("utf-8")), 10)
            self.assertTrue(rec.truncated)


if __name__ == "__main__":
    unittest.main()
