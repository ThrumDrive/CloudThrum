"""Bounded private rotating file logger and credential-value sanitization."""

from __future__ import annotations

import logging
import logging.handlers
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path

_SUPPRESS_LINE_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})",
    re.IGNORECASE,
)

_JSON_SECRET_RE = re.compile(
    r'("(?:refresh_token|access_token|id_token|client_secret|password|secret|authorization)"'
    r'\s*:\s*)"(?:[^"\\]|\\.)*"',
    re.IGNORECASE,
)

_KV_SECRET_RE = re.compile(
    r"\b(refresh_token|access_token|id_token|client_secret|password|secret|token|authorization|cookie)\b"
    r"(\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)

_AUTH_SCHEME_RE = re.compile(
    r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+",
    re.IGNORECASE,
)


def sanitize_log_line(line: str, max_chars: int = 8192) -> str:
    """Sanitize control chars and redact credential values before any sink.

    Note: Best-effort pattern redaction is not exhaustive against arbitrary
    unknown secret formats.
    """
    cleaned = "".join(ch if (ch >= " " or ch == "\t") else " " for ch in line)
    if _SUPPRESS_LINE_RE.search(cleaned):
        return "[SUPPRESSED SENSITIVE RECORD]"
    cleaned = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _JSON_SECRET_RE.sub(r'\1"[REDACTED]"', cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", cleaned)
    if len(cleaned) > max_chars:
        return cleaned[:max_chars] + " [truncated]"
    return cleaned


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler enforcing private files, no symlinks/hardlinks, and fd chmod."""

    def __init__(self, *args, **kwargs) -> None:
        self.last_emit_error: Exception | None = None
        super().__init__(*args, **kwargs)

    def _open(self):  # type: ignore[override]
        target = Path(self.baseFilename)
        try:
            lst = os.lstat(target)
            if stat.S_ISLNK(lst.st_mode):
                raise OSError(f"Refusing symlink log file: {target}")
            if not stat.S_ISREG(lst.st_mode):
                raise OSError(f"Log file is not a regular file: {target}")
        except FileNotFoundError:
            pass

        flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(self.baseFilename, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Log file is not a regular file: {target}")
            if st.st_nlink > 1:
                raise OSError(f"Refusing hardlinked log file: {target}")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise OSError(f"Unsafe ownership on log file: {target}")
            os.fchmod(fd, 0o600)
        except Exception:
            os.close(fd)
            raise
        return os.fdopen(fd, self.mode, encoding=self.encoding)

    def handleError(self, record: logging.LogRecord) -> None:  # type: ignore[override]
        _, exc, _ = os.sys.exc_info()
        self.last_emit_error = exc if isinstance(exc, Exception) else OSError("log emit error")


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

    def _validate_parent_dir(self) -> None:
        parent = self.log_file.parent
        for candidate in reversed([parent, *parent.parents]):
            if candidate.is_symlink():
                raise OSError(f"Refusing symlink in log directory path: {candidate}")
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if parent.is_symlink():
            raise OSError(f"Log directory must not be a symlink: {parent}")
        st = os.lstat(parent)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"Log parent is not a directory: {parent}")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise OSError(f"Unsafe ownership on log directory: {parent}")
        os.chmod(parent, 0o700)

    def _ensure_handler(self) -> _PrivateRotatingFileHandler | None:
        if self._handler is not None:
            return self._handler
        try:
            self._validate_parent_dir()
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
        handler.last_emit_error = None
        sanitized = sanitize_log_line(line)
        try:
            record = self._logger.makeRecord(
                self._logger.name,
                logging.INFO,
                fn="",
                lno=0,
                msg="%s",
                args=(sanitized,),
                exc_info=None,
            )
            handler.emit(record)
            if handler.last_emit_error is not None:
                self._record_error(
                    f"Activity log write failed ({handler.last_emit_error})."
                )
                return False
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
