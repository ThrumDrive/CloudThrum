"""Tests for incremental UTF-8 decoding and bounded line buffering."""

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


if __name__ == "__main__":
    unittest.main()
