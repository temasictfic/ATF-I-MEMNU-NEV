"""Crash-safe atomic file writes for the desktop host.

Writes to a temporary file in the target's parent directory, flushes and
fsyncs it, then swaps it into place with ``os.replace`` (retrying transient
Windows sharing violations). On any error, the temporary file is removed so
failed writes never leave orphaned ``.tmp`` files behind.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_BASE_SEC = 0.02


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp_name, target)
                break
            except PermissionError:
                # Transient sharing violations (AV / Search Indexer) on Windows/NTFS.
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(_REPLACE_BACKOFF_BASE_SEC * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path | str, text: str, encoding: str = "utf-8") -> None:
    atomic_write_bytes(path, text.encode(encoding))
