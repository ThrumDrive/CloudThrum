"""Bounded in-memory line history for UI and diagnostics."""

from __future__ import annotations

from collections import deque


class BoundedLineBuffer:
    """Fixed-capacity ring buffer of text lines."""

    def __init__(self, max_lines: int = 1000) -> None:
        if max_lines <= 0:
            raise ValueError("max_lines must be positive.")
        self._lines: deque[str] = deque(maxlen=max_lines)

    def append(self, line: str) -> None:
        """Append a single line, evicting the oldest if at capacity."""
        self._lines.append(line)

    def extend(self, lines: list[str]) -> None:
        """Append multiple lines in order."""
        self._lines.extend(lines)

    def lines(self) -> list[str]:
        """Return a snapshot list of buffered lines."""
        return list(self._lines)

    def __len__(self) -> int:
        return len(self._lines)
