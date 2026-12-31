"""Incremental UTF-8 decoding and bounded line buffering."""

from __future__ import annotations

import codecs


class IncrementalLineDecoder:
    """Decode byte chunks incrementally into complete UTF-8 lines."""

    def __init__(self, max_line_bytes: int = 64 * 1024) -> None:
        if max_line_bytes <= 0:
            raise ValueError("max_line_bytes must be positive.")
        self._max_line_bytes = max_line_bytes
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""

    def feed(self, chunk: bytes) -> list[str]:
        """Decode `chunk` and return any newly completed lines."""
        if not chunk:
            return []

        text = self._decoder.decode(chunk, final=False)
        return self._consume_text(text)

    def flush(self) -> list[str]:
        """Flush remaining decoder state and any buffered partial line on exit."""
        tail = self._decoder.decode(b"", final=True)
        lines = self._consume_text(tail)
        if self._buffer:
            lines.append(self._buffer.rstrip("\r"))
            self._buffer = ""
        return lines

    def _consume_text(self, text: str) -> list[str]:
        if not text:
            return []

        self._buffer += text
        lines: list[str] = []

        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            lines.append(line.rstrip("\r"))

        # Bound memory if a subprocess emits an unbounded line without newlines.
        if len(self._buffer) > self._max_line_bytes:
            lines.append(self._buffer[: self._max_line_bytes].rstrip("\r"))
            self._buffer = self._buffer[self._max_line_bytes :]

        return lines
