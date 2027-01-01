"""Incremental UTF-8 decoding with strict UTF-8 byte-budgeted records."""

from __future__ import annotations

import codecs
from dataclasses import dataclass


@dataclass(frozen=True)
class DecodedRecord:
    """A decoded output record, marked if it exceeded `max_line_bytes` UTF-8 bytes."""

    text: str
    truncated: bool = False


def _split_utf8_prefix(text: str, max_bytes: int) -> tuple[str, str]:
    """Split `text` so the prefix encodes to at most `max_bytes` UTF-8 bytes."""
    if not text:
        return "", ""
    # Fast path for ASCII or short strings.
    candidate = text[:max_bytes]
    encoded = candidate.encode("utf-8")
    if len(encoded) <= max_bytes:
        return candidate, text[len(candidate) :]

    # Binary search the exact character boundary within candidate.
    lo, hi = 1, len(candidate)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(candidate[:mid].encode("utf-8")) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    if len(candidate[:lo].encode("utf-8")) > max_bytes:
        # Single code point exceeds max_bytes (e.g. max_bytes < 4).
        return "", text
    return candidate[:lo], text[lo:]


class IncrementalLineDecoder:
    """Decode byte chunks incrementally into UTF-8 byte-bounded lines in linear time."""

    def __init__(self, max_line_bytes: int = 64 * 1024) -> None:
        if max_line_bytes <= 0:
            raise ValueError("max_line_bytes must be positive.")
        self._max_line_bytes = max_line_bytes
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending_parts: list[str] = []
        self._pending_bytes = 0
        self._in_truncated_line = False

    def feed(self, chunk: bytes) -> list[str]:
        """Decode `chunk` and return completed line strings."""
        return [rec.text for rec in self.feed_records(chunk)]

    def flush(self) -> list[str]:
        """Flush remaining decoder state and any buffered partial line on exit."""
        return [rec.text for rec in self.flush_records()]

    def feed_records(self, chunk: bytes) -> list[DecodedRecord]:
        """Decode `chunk` and return UTF-8 byte-bounded DecodedRecord items."""
        if not chunk:
            return []
        text = self._decoder.decode(chunk, final=False)
        return self._consume_text(text)

    def flush_records(self) -> list[DecodedRecord]:
        """Flush remaining decoder state and any buffered partial line on exit."""
        tail = self._decoder.decode(b"", final=True)
        records = self._consume_text(tail)
        if self._pending_parts:
            remaining = "".join(self._pending_parts)
            self._pending_parts.clear()
            self._pending_bytes = 0
            while remaining:
                seg, rest = _split_utf8_prefix(remaining, self._max_line_bytes)
                if not seg:
                    break
                if rest:
                    self._in_truncated_line = True
                records.append(
                    DecodedRecord(
                        text=seg.rstrip("\r"),
                        truncated=self._in_truncated_line,
                    )
                )
                remaining = rest
        self._in_truncated_line = False
        return records

    def _consume_text(self, text: str) -> list[DecodedRecord]:
        if not text:
            return []

        records: list[DecodedRecord] = []
        pos = 0
        n = len(text)

        while pos < n:
            nl_idx = text.find("\n", pos)
            if nl_idx == -1:
                self._append_fragment(text[pos:], records)
                break
            self._append_fragment(text[pos:nl_idx], records)
            line = "".join(self._pending_parts).rstrip("\r")
            self._pending_parts.clear()
            self._pending_bytes = 0
            records.append(
                DecodedRecord(text=line, truncated=self._in_truncated_line)
            )
            self._in_truncated_line = False
            pos = nl_idx + 1

        return records

    def _append_fragment(self, fragment: str, records: list[DecodedRecord]) -> None:
        if not fragment:
            return
        frag_bytes = len(fragment.encode("utf-8"))
        if self._pending_bytes + frag_bytes <= self._max_line_bytes:
            self._pending_parts.append(fragment)
            self._pending_bytes += frag_bytes
            return

        # Combine with bounded pending buffer and emit full max_line_bytes segments.
        combined = "".join(self._pending_parts) + fragment
        self._pending_parts.clear()
        self._pending_bytes = 0

        while len(combined.encode("utf-8")) > self._max_line_bytes:
            seg, rest = _split_utf8_prefix(combined, self._max_line_bytes)
            if not seg:
                break
            self._in_truncated_line = True
            records.append(
                DecodedRecord(text=seg.rstrip("\r"), truncated=True)
            )
            combined = rest

        if combined:
            self._pending_parts.append(combined)
            self._pending_bytes = len(combined.encode("utf-8"))
