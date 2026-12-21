"""Single running instance (replaces Electron's requestSingleInstanceLock).

The first instance listens on a per-user local endpoint: a named pipe on
Windows, a Unix socket elsewhere. A second launch connects, asks the first
instance to bring its window to the front, and exits. Without this a
double-click would start a second backend and a second updater.
"""

from __future__ import annotations

import ctypes
import getpass
import hashlib
import logging
import os
import sys
import tempfile
import threading
from collections.abc import Callable
from multiprocessing.connection import Client, Listener
from pathlib import Path

logger = logging.getLogger("atfi.single_instance")

_MESSAGE = b"activate"
_SHUTDOWN = b"shutdown"
_MAX_MESSAGE_BYTES = 64
_ASFW_ANY = 0xFFFFFFFF


_MAX_UNIX_SOCKET_PATH_BYTES = 100


def _endpoint(runtime_dir: Path, name_suffix: str = "") -> tuple[str, str]:
    user = hashlib.sha256(getpass.getuser().encode("utf-8", "replace")).hexdigest()[:16]
    suffix = f"-{name_suffix}" if name_suffix else ""
    if sys.platform == "win32":
        return rf"\\.\pipe\atfi-memnu-app-{user}{suffix}", "AF_PIPE"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    path = str(runtime_dir / f"instance-{user}{suffix}.sock")
    if len(path.encode("utf-8", "replace")) >= _MAX_UNIX_SOCKET_PATH_BYTES:
        digest = hashlib.sha256(f"{runtime_dir}:{user}{suffix}".encode("utf-8", "replace")).hexdigest()[:16]
        path = str(Path(tempfile.gettempdir()) / f"atfi-{digest}.sock")
    return path, "AF_UNIX"


def _authkey() -> bytes:
    return hashlib.sha256(f"atfi-memnu:{getpass.getuser()}".encode()).digest()


class SingleInstance:
    def __init__(self, runtime_dir: Path, *, name_suffix: str = "") -> None:
        self._address, self._family = _endpoint(runtime_dir, name_suffix=name_suffix)
        self._listener: Listener | None = None
        self._thread: threading.Thread | None = None
        self._closed = threading.Event()
        self._cb_lock = threading.Lock()
        self._on_activate: Callable[[], None] | None = None
        self._pending_activate = False

    def set_on_activate(self, on_activate: Callable[[], None]) -> None:
        """Bind (or replace) the activation callback once the window is ready."""
        fire_now = False
        with self._cb_lock:
            self._on_activate = on_activate
            if self._pending_activate:
                self._pending_activate = False
                fire_now = True
        if fire_now:
            on_activate()

    def _dispatch_activate(self) -> None:
        with self._cb_lock:
            cb = self._on_activate
            if cb is None:
                self._pending_activate = True
                return
        cb()

    def notify_existing(self) -> bool:
        """True if another instance is running (and was asked to activate)."""
        try:
            conn = Client(self._address, family=self._family, authkey=_authkey())
        except (OSError, EOFError):
            return False
        try:
            if sys.platform == "win32":
                # Hand the new launch's foreground-activation right over to the
                # running instance so SetForegroundWindow raises its window.
                try:
                    ctypes.windll.user32.AllowSetForegroundWindow(ctypes.c_uint32(_ASFW_ANY))
                except Exception:  # noqa: BLE001
                    pass
            conn.send_bytes(_MESSAGE)
        finally:
            conn.close()
        return True

    def acquire_or_notify(self, on_activate: Callable[[], None] | None = None) -> bool:
        """Atomically acquire single-instance ownership or activate the existing one.

        Returns True if this process owns the instance lock, False if another
        instance already owns it (and was notified to come to the front).
        """
        if self._family == "AF_UNIX" and os.path.exists(self._address):
            if self.notify_existing():
                return False
            try:
                os.unlink(self._address)
            except OSError:
                pass
        try:
            self.listen(on_activate)
            return True
        except OSError:
            self.notify_existing()
            return False

    def listen(self, on_activate: Callable[[], None] | None = None) -> None:
        if on_activate is not None:
            self.set_on_activate(on_activate)
        self._closed.clear()
        if self._family == "AF_UNIX" and os.path.exists(self._address):
            os.unlink(self._address)  # stale socket from a crashed run
        self._listener = Listener(self._address, family=self._family, authkey=_authkey())
        if self._family == "AF_UNIX":
            try:
                os.chmod(self._address, 0o600)
            except OSError:
                pass

        listener = self._listener

        def serve() -> None:
            while not self._closed.is_set():
                try:
                    conn = listener.accept()
                except (OSError, EOFError):
                    return
                except Exception:  # noqa: BLE001  (bad authkey etc.)
                    continue
                try:
                    msg = conn.recv_bytes(_MAX_MESSAGE_BYTES)
                    if msg == _SHUTDOWN or self._closed.is_set():
                        return
                    if msg == _MESSAGE:
                        self._dispatch_activate()
                except Exception:  # noqa: BLE001
                    logger.debug("ignoring malformed activation request", exc_info=True)
                finally:
                    conn.close()

        self._thread = threading.Thread(target=serve, name="single-instance", daemon=True)
        self._thread.start()

    def close(self) -> None:
        with self._cb_lock:
            listener = self._listener
            thread = self._thread
            self._listener = None
            self._thread = None

        is_other_thread = thread is not None and threading.current_thread() is not thread

        if self._family == "AF_PIPE":
            if listener is not None and thread is not None and thread.is_alive() and is_other_thread:
                # On Windows, PipeListener.close() does not close the pipe handle
                # already popped by accept(). Wake the server loop with a local
                # shutdown sentinel *before* setting _closed so serve() is
                # guaranteed to accept and complete the auth handshake instead
                # of exiting early and leaving Client() blocked forever in
                # answer_challenge().
                try:
                    conn = Client(self._address, family=self._family, authkey=_authkey())
                    try:
                        conn.send_bytes(_SHUTDOWN)
                    finally:
                        conn.close()
                except (OSError, EOFError):
                    pass
            self._closed.set()
            if thread is not None and thread.is_alive() and is_other_thread:
                thread.join(timeout=2.0)
            if listener is not None:
                try:
                    listener.close()
                except OSError:
                    pass
            return

        self._closed.set()
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        if thread is not None and thread.is_alive() and is_other_thread:
            thread.join(timeout=2.0)
