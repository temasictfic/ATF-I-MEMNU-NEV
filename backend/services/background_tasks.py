"""Strong references for fire-and-forget asyncio tasks.

``asyncio.create_task`` only keeps a *weak* reference to the task it
returns, so a job started with a bare ``asyncio.create_task(...)`` can be
garbage-collected mid-flight (documented CPython behaviour). Verification
jobs, the NER preload and similar background work are spawned through
:func:`spawn` instead, which keeps them alive until they finish and lets the
app's lifespan shutdown cancel and await everything that is still running.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger("atfi.backend")

_tasks: set[asyncio.Task[Any]] = set()
_shutdown_events: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Event] = (
    weakref.WeakKeyDictionary()
)


def get_shutdown_event() -> asyncio.Event:
    """Return an asyncio.Event for the running loop that is set on server shutdown."""
    loop = asyncio.get_running_loop()
    ev = _shutdown_events.get(loop)
    if ev is None:
        ev = asyncio.Event()
        _shutdown_events[loop] = ev
    return ev


def signal_shutdown(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Signal in-flight request handlers that the server is shutting down.

    Safe to call from the event loop thread or from another thread (e.g.
    ``BackendHost.stop``). Runs *before* uvicorn's graceful-shutdown wait so
    long-running inference/RPC handlers can unwind immediately instead of
    hitting ``timeout_graceful_shutdown``.
    """
    target = loop
    if target is None:
        try:
            target = asyncio.get_running_loop()
        except RuntimeError:
            return
    if target.is_closed():
        return
    ev = _shutdown_events.get(target)
    if ev is None:
        ev = asyncio.Event()
        _shutdown_events[target] = ev
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is target:
        ev.set()
    else:
        try:
            target.call_soon_threadsafe(ev.set)
        except RuntimeError:
            pass


def _on_task_done(task: asyncio.Task[Any]) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "Unhandled exception in background task %s",
            task.get_name(),
            exc_info=(type(exc), exc, exc.__traceback__),
        )


def spawn(coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_on_task_done)
    return task


def running() -> list[asyncio.Task[Any]]:
    return [t for t in _tasks if not t.done()]


async def cancel_all(timeout: float = 5.0) -> None:
    """Cancel every tracked task and wait (bounded) for them to unwind."""
    pending = running()
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=timeout)
