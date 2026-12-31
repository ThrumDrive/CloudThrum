"""Incremental UTF-8 decoding with bounded line records and truncation tracking."""

from __future__ import annotations

import codecs
from dataclasses import dataclass


@dataclass(frozen=True)
class DecodedRecord:
    """A decoded output record, marked if it exceeded `max_line_bytes`."""

    text: str
    truncated: bool = False


class IncrementalLineDecoder:
    """Decode byte chunks incrementally into bounded UTF-8 lines."""

    def __init__(self, max_line_bytes: int = 64 * 1024) -> None:
        if max_line_bytes <= 0:
            raise ValueError("max_line_bytes must be positive.")
        self._max_line_bytes = max_line_bytes
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._in_truncated_line = False

    def feed(self, chunk: bytes) -> list[str]:
        """Decode `chunk` and return completed line strings."""
        return [rec.text for rec in self.feed_records(chunk)]

    def flush(self) -> list[str]:
        """Flush remaining decoder state and any buffered partial line on exit."""
        return [rec.text for rec in self.flush_records()]

    def feed_records(self, chunk: bytes) -> list[DecodedRecord]:
        """Decode `chunk` and return bounded DecodedRecord items."""
        if not chunk:
            return []

        text = self._decoder.decode(chunk, final=False)
        return self._consume_text(text)

    def flush_records(self) -> list[DecodedRecord]:
        """Flush remaining decoder state and any buffered partial line on exit."""
        tail = self._decoder.decode(b"", final=True)
        records = self._consume_text(tail)
        if self._buffer:
            while len(self._buffer) > self._max_line_bytes:
                segment = self._buffer[: self._max_line_bytes].rstrip("\r")
                self._buffer = self._buffer[self._max_line_bytes :]
                self._in_truncated_line = True
                records.append(DecodedRecord(text=segment, truncated=True))
            records.append(
                DecodedRecord(
                    text=self._buffer.rstrip("\r"),
                    truncated=self._in_truncated_line,
                )
            )
            self._buffer = ""
        self._in_truncated_line = False
        return records

    def _consume_text(self, text: str) -> list[DecodedRecord]:
        if not text:
            return []

        self._buffer += text
        records: list[DecodedRecord] = []

        while True:
            nl_idx = self._buffer.find("\n")
            if nl_idx != -1 and nl_idx <= self._max_line_bytes:
                line = self._buffer[:nl_idx].rstrip("\r")
                self._buffer = self._buffer[nl_idx + 1 :]
                records.append(
                    DecodedRecord(text=line, truncated=self._in_truncated_line)
                )
                self._in_truncated_line = False
                continue

            if len(self._buffer) > self._max_line_bytes:
                segment = self._buffer[: self._max_line_bytes].rstrip("\r")
                self._buffer = self._buffer[self._max_line_bytes :]
                self._in_truncated_line = True
                records.append(DecodedRecord(text=segment, truncated=True))
                continue

            break

        return records
