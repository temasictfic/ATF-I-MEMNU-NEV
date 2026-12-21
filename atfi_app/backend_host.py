"""Runs the FastAPI backend in-process (replaces src/main/python-bridge.ts).

Electron spawned a separate PyInstaller executable, picked a "free" port by
opening and closing a probe socket (a TOCTOU race the old code
acknowledged), polled /api/health and /api/ready over HTTP, and killed the
process tree with ``taskkill /F`` on exit, which could truncate cache
files.

Here the host binds the loopback socket itself (``SO_EXCLUSIVEADDRUSE`` on
Windows; uvicorn's own bind sets ``SO_REUSEADDR``, which permits port
hijacking there) and hands it to uvicorn, which serves on a background
thread. Readiness is read in-process, and shutdown is graceful: the
lifespan cancels verification work and flushes state before the loop exits.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import socket
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger("atfi.backend_host")

# Preferred loopback port for the desktop app so WebView2 keeps a stable origin
# across launches, enabling Chromium's HTTP cache and V8 compiled bytecode
# cache for Vite's content-hashed assets (huge help on older Windows 10 CPUs).
# Falls back to an ephemeral port (0) if another process holds this port.
# Security still relies on SO_EXCLUSIVEADDRUSE, Host/Origin checks, and the
# fresh per-launch token injected into index.html.
PREFERRED_LOOPBACK_PORT = 47821


def _bind_once(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
        sock.setblocking(False)
        return sock
    except BaseException:
        sock.close()
        raise


def bind_loopback_socket(port: int = 0, *, preferred_port: int | None = None) -> socket.socket:
    if port == 0 and preferred_port:
        try:
            return _bind_once(preferred_port)
        except OSError:
            logger.debug("Preferred loopback port %d busy; falling back to ephemeral port", preferred_port)
    return _bind_once(port)


def prepare_backend_import(
    backend_dir: Path,
    *,
    output_dir: Path,
    model_dir: Path | None,
    exclusion_model_dir: Path | None = None,
) -> None:
    """Configure environment + sys.path before anything imports the backend.

    The backend reads ``ATFI_*`` settings at import time (pydantic-settings),
    so this must run first.
    """
    os.environ["ATFI_OUTPUT_DIR"] = str(output_dir)
    os.environ["PYTHONUTF8"] = "1"
    if model_dir is not None:
        os.environ["ATFI_NER_LOCAL_MODEL_PATH"] = str(model_dir)
    if exclusion_model_dir is not None:
        os.environ["ATFI_EXCLUSION_LOCAL_MODEL_PATH"] = str(exclusion_model_dir)
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))


class BackendHost:
    def __init__(
        self,
        *,
        frontend_dir: Path | None,
        boot_info: Callable[[], dict[str, Any]],
        extra_routers: list[Any] | None = None,
        extra_routers_factory: Callable[[], list[Any]] | None = None,
        on_loop_ready: Callable[[asyncio.AbstractEventLoop], None] | None = None,
        on_startup_failed: Callable[[BaseException], None] | None = None,
        port: int = 0,
        dev_origins: list[str] | None = None,
        token: str | None = None,
        defer_model_preload: bool = False,
        prefer_stable_port: bool = False,
    ) -> None:
        self.token = token if token is not None else secrets.token_urlsafe(32)
        self._sock = bind_loopback_socket(
            port,
            preferred_port=PREFERRED_LOOPBACK_PORT if prefer_stable_port else None,
        )
        self.port: int = self._sock.getsockname()[1]
        self._frontend_dir = frontend_dir
        self._boot_info = boot_info
        self._extra_routers = list(extra_routers or ())
        self._extra_routers_factory = extra_routers_factory
        self._dev_origins = dev_origins
        self._user_loop_cb = on_loop_ready
        self._on_startup_failed = on_startup_failed
        self._defer_model_preload = defer_model_preload
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server = None
        self._server_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._failure: BaseException | None = None
        self._started_event = threading.Event()
        self._done_event = threading.Event()
        self._stop_requested = threading.Event()
        self._preload_lock = threading.Lock()
        self._preload_requested = False
        self._preload_scheduled = False

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def _on_loop_ready(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        if self._user_loop_cb is not None:
            self._user_loop_cb(loop)
        should_preload = False
        with self._preload_lock:
            if self._preload_requested and not self._preload_scheduled:
                self._preload_scheduled = True
                should_preload = True
        if should_preload:
            self._schedule_preload(loop)

    def _schedule_preload(self, loop: asyncio.AbstractEventLoop) -> None:
        def _spawn_on_loop() -> None:
            from main import preload_models
            from services.background_tasks import spawn

            spawn(preload_models(), name="models-preload")

        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(_spawn_on_loop)
        except RuntimeError:
            pass

    def trigger_model_preload(self) -> None:
        """Start deferred ONNX model preloading once the window is up. Idempotent."""
        with self._preload_lock:
            self._preload_requested = True
            loop = self._loop
            if loop is None or self._preload_scheduled:
                return
            self._preload_scheduled = True
        self._schedule_preload(loop)

    def start(self) -> None:
        """Import and start the FastAPI/uvicorn server on a background thread.

        The listening socket is already bound in ``__init__`` so the caller can
        bring up the WebView2 window in parallel while FastAPI/uvicorn import
        and initialize on this thread.
        """

        def run() -> None:
            started_ok = False
            try:
                if self._stop_requested.is_set():
                    return
                import uvicorn
                from config import settings  # backend package
                from main import create_app

                if self._stop_requested.is_set():
                    return
                routers = list(self._extra_routers)
                if self._extra_routers_factory is not None:
                    routers.extend(self._extra_routers_factory())

                settings.port = self.port
                app = create_app(
                    token=self.token,
                    frontend_dir=self._frontend_dir,
                    boot_info=self._boot_info,
                    dev_origins=self._dev_origins,
                    on_loop_ready=self._on_loop_ready,
                    extra_routers=routers,
                    defer_model_preload=self._defer_model_preload,
                )
                # On Windows, CPython's ProactorEventLoop calls sock.shutdown()
                # without catching OSError in _ProactorBasePipeTransport._call_connection_lost.
                # When WebView2 closes and resets its loopback connections, that raises
                # WinError 10054 before server._detach(self), stranding server.wait_closed()
                # until timeout_graceful_shutdown expires. SelectorEventLoop closes sockets
                # without that shutdown() call and we don't use asyncio subprocesses.
                loop_name = "asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto"
                config = uvicorn.Config(
                    app,
                    log_config=None,  # keep the host's logging configuration
                    loop=loop_name,
                    ws="websockets-sansio",
                    lifespan="on",
                    timeout_graceful_shutdown=5,
                    access_log=False,
                )

                class _NotifyingServer(uvicorn.Server):
                    async def startup(self_srv, sockets=None) -> None:  # noqa: N805
                        await super().startup(sockets=sockets)
                        if self_srv.started:
                            nonlocal started_ok
                            started_ok = True
                            self._started_event.set()

                    async def shutdown(self_srv, sockets=None) -> None:  # noqa: N805
                        from services.background_tasks import signal_shutdown

                        signal_shutdown()
                        await super().shutdown(sockets=sockets)

                server = _NotifyingServer(config)
                with self._server_lock:
                    self._server = server
                    if self._stop_requested.is_set():
                        return
                server.run(sockets=[self._sock])
                if not started_ok and not self._stop_requested.is_set():
                    raise RuntimeError("Backend server exited before becoming ready")
            except BaseException as exc:  # noqa: BLE001 - includes uvicorn's SystemExit
                self._failure = exc
                logger.exception("Backend server stopped with an error")
                if not started_ok and not self._stop_requested.is_set() and self._on_startup_failed is not None:
                    try:
                        self._on_startup_failed(exc)
                    except Exception:  # noqa: BLE001
                        logger.exception("on_startup_failed callback raised")
            finally:
                if not started_ok:
                    try:
                        self._sock.close()
                    except OSError:
                        pass
                self._done_event.set()
                self._started_event.set()

        self._thread = threading.Thread(target=run, name="backend", daemon=True)
        self._thread.start()

    def wait_started(self, timeout: float = 60.0) -> None:
        """Block until uvicorn is serving. Raises with the failure reason otherwise."""
        assert self._thread is not None
        if not self._started_event.wait(timeout):
            raise TimeoutError(f"Backend did not start within {timeout:.0f}s")
        with self._server_lock:
            server = self._server
        if server is not None and server.started:
            return
        raise RuntimeError(f"Backend exited during startup: {self._failure!r}")

    def run_coroutine(self, coro) -> Any:  # noqa: ANN001
        """Schedule a coroutine on the server loop (thread-safe); returns a Future."""
        if self._loop is None or self._loop.is_closed():
            coro.close()
            raise RuntimeError("Backend loop is not running")
        try:
            return asyncio.run_coroutine_threadsafe(coro, self._loop)
        except RuntimeError:
            coro.close()
            raise

    def reload_ner(self, model_dir: Path) -> None:
        if not self._started_event.wait(60.0) or self._loop is None:
            logger.warning("Skipping NER model hot-reload: backend is not running")
            return
        from services.ner_model_manager import reload_pipeline

        ok = self.run_coroutine(reload_pipeline(str(model_dir))).result(timeout=300)
        logger.info("NER model hot-reload %s", "succeeded" if ok else "failed")

    def reload_exclusion_model(self, model_dir: Path) -> None:
        if not self._started_event.wait(60.0) or self._loop is None:
            logger.warning("Skipping exclusion model hot-reload: backend is not running")
            return
        from services.exclusion_model_manager import reload_exclusion_pipeline

        ok = self.run_coroutine(reload_exclusion_pipeline(str(model_dir))).result(timeout=300)
        logger.info("Exclusion model hot-reload %s", "succeeded" if ok else "failed")

    def stop(self, timeout: float = 15.0) -> None:
        self._stop_requested.set()
        if self._thread is None:
            try:
                self._sock.close()
            except OSError:
                pass
            return
        with self._server_lock:
            server = self._server
            if server is not None:
                server.should_exit = True
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                from services.background_tasks import signal_shutdown

                signal_shutdown(loop)
            except Exception:  # noqa: BLE001
                pass
        self._thread.join(timeout)
        if self._thread.is_alive():
            logger.warning("Backend did not stop within %.0fs; forcing exit", timeout)
            with self._server_lock:
                server = self._server
                if server is not None:
                    server.force_exit = True
            self._thread.join(3)
