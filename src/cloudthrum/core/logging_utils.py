"""Bounded private rotating file logger that never crashes or blocks shutdown."""

from __future__ import annotations

import logging
import logging.handlers
import os
from collections.abc import Callable
from pathlib import Path


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler enforcing 0o600 permissions on created/rotated files."""

    def _open(self):  # type: ignore[override]
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


class PrivateRotatingLogger:
    """Resilient, bounded, private rotating logger for CloudThrum activity."""

    def __init__(
        self,
        log_file: Path,
        max_bytes: int = 512 * 1024,
        backup_count: int = 3,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self.log_file = log_file
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._on_error = on_error
        self.last_error: str | None = None
        self._handler: _PrivateRotatingFileHandler | None = None
        self._logger = logging.getLogger(f"cloudthrum.activity.{id(self)}")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        self._error_reported = False

    def _ensure_handler(self) -> _PrivateRotatingFileHandler | None:
        if self._handler is not None:
            return self._handler
        try:
            self.log_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.log_file.parent, 0o700)
            handler = _PrivateRotatingFileHandler(
                self.log_file,
                maxBytes=self.max_bytes,
                backupCount=self.backup_count,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
            )
            self._logger.addHandler(handler)
            self._handler = handler
            return handler
        except OSError as exc:
            self._record_error(f"Activity logging unavailable ({exc}).")
            return None

    def _record_error(self, message: str) -> None:
        self.last_error = message
        if not self._error_reported and self._on_error is not None:
            self._error_reported = True
            try:
                self._on_error(message)
            except Exception:
                pass

    def write_line(self, line: str) -> bool:
        """Write a single sanitized line to the rotating log without raising."""
        handler = self._ensure_handler()
        if handler is None:
            return False
        try:
            record = self._logger.makeRecord(
                self._logger.name,
                logging.INFO,
                fn="",
                lno=0,
                msg="%s",
                args=(line,),
                exc_info=None,
            )
            handler.emit(record)
            return True
        except Exception as exc:
            self._record_error(f"Activity log write failed ({exc}).")
            return False

    def close(self) -> None:
        """Flush and close the underlying handler safely."""
        if self._handler is None:
            return
        handler = self._handler
        self._handler = None
        try:
            self._logger.removeHandler(handler)
            handler.flush()
            handler.close()
        except Exception as exc:
            self._record_error(f"Activity log close failed ({exc}).")
