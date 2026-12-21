"""Application logging.

Electron only logged to a console that packaged builds never showed. The
host now writes a rotating log file to ``%LOCALAPPDATA%\\atfi-memnu-app\\logs``
and also logs to stderr in development. In a windowed (no-console)
PyInstaller build ``sys.stdout``/``sys.stderr`` are ``None``: they are
pointed at the log so stray prints and tracebacks aren't lost, and so
libraries that call ``sys.stdout.isatty()`` don't crash.
"""

from __future__ import annotations

import io
import logging
import re
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_SECRET_QUERY_RE = re.compile(
    r"((?:api_?key|apikey|refresh_?token|access_?token|token|key)=)[^&\s\"']+",
    re.IGNORECASE,
)


class _SecretRedactingFilter(logging.Filter):
    """Mask query-string tokens/API keys (e.g. uvicorn's /api/ws?token=...) in logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        redacted = _SECRET_QUERY_RE.sub(r"\1***", msg)
        if redacted != msg:
            record.msg = redacted
            record.args = None
        return True


class _LogWriter(io.TextIOBase):
    def __init__(self, logger: logging.Logger, level: int) -> None:
        self._logger = logger
        self._level = level
        self._buffer = ""
        self._lock = threading.Lock()
        self._local = threading.local()

    def write(self, text: str) -> int:  # type: ignore[override]
        if getattr(self._local, "in_write", False):
            # Guard against recursion when RotatingFileHandler.handleError()
            # writes a traceback back to sys.stderr on Windows rollover errors.
            return len(text)
        lines: list[str] = []
        with self._lock:
            self._buffer += text
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                if line.strip():
                    lines.append(line.rstrip())
        if lines:
            self._local.in_write = True
            try:
                for line in lines:
                    self._logger.log(self._level, line)
            finally:
                self._local.in_write = False
        return len(text)

    def flush(self) -> None:
        if getattr(self._local, "in_write", False):
            return
        with self._lock:
            remaining = self._buffer
            self._buffer = ""
        if remaining.strip():
            self._local.in_write = True
            try:
                self._logger.log(self._level, remaining.rstrip())
            finally:
                self._local.in_write = False

    def isatty(self) -> bool:
        return False


def configure(log_dir: Path, *, verbose: bool = False) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "app.log"

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass

    secret_filter = _SecretRedactingFilter()

    file_handler = RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(_FORMAT))
    file_handler.addFilter(secret_filter)
    root.addHandler(file_handler)

    if sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter(_FORMAT))
        console.addFilter(secret_filter)
        root.addHandler(console)
    else:
        sys.stderr = _LogWriter(logging.getLogger("stderr"), logging.ERROR)  # type: ignore[assignment]
    if sys.stdout is None:
        sys.stdout = _LogWriter(logging.getLogger("stdout"), logging.INFO)  # type: ignore[assignment]

    # Quiet chatty libraries.
    for name in ("uvicorn.access", "pywebview", "asyncio"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return log_file
