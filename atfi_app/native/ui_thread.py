"""Marshal work onto the WinForms UI thread.

WebView2 objects may only be touched on the thread that created them (the
pywebview STA GUI thread). Host RPCs arrive on uvicorn worker threads, so
they go through ``invoke`` (synchronous, propagates exceptions) or ``post``
(fire-and-forget).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypeVar

from System import Action  # type: ignore[import-not-found]

logger = logging.getLogger("atfi.native.ui")

T = TypeVar("T")


class UiThread:
    def __init__(self, control: Any) -> None:
        self._control = control  # any WinForms control owned by the UI thread

    def invoke(self, fn: Callable[[], T]) -> T:
        if self._control.IsDisposed or not self._control.IsHandleCreated:
            raise RuntimeError("UI is shutting down")
        if not self._control.InvokeRequired:
            return fn()
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["result"] = fn()
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc

        try:
            self._control.Invoke(Action(run))
        except Exception as exc:  # noqa: BLE001
            if self._control.IsDisposed or not self._control.IsHandleCreated:
                raise RuntimeError("UI is shutting down") from exc
            raise
        if "error" in box:
            raise box["error"]
        return box.get("result")  # type: ignore[return-value]

    def post(self, fn: Callable[[], Any]) -> None:
        def run() -> None:
            if self._control.IsDisposed:
                return
            try:
                fn()
            except Exception:  # noqa: BLE001
                logger.exception("UI task failed")

        if self._control.IsDisposed or not self._control.IsHandleCreated:
            return
        try:
            self._control.BeginInvoke(Action(run))
        except Exception:  # noqa: BLE001
            logger.debug("UI post dropped during shutdown", exc_info=True)


def wait_task(task: Any, timeout: float) -> Any:
    """Block a worker thread until a .NET Task completes; return its Result.

    WebView2 completes its tasks on the UI thread via the message loop, so
    this must never be called *on* the UI thread.
    """
    try:
        completed = task.Wait(int(timeout * 1000))
    except Exception:
        if getattr(task, "IsFaulted", False) and getattr(task, "Exception", None) is not None:
            raise RuntimeError(str(task.Exception.GetBaseException().Message)) from None
        if getattr(task, "IsCanceled", False):
            raise RuntimeError("WebView2 operation was cancelled") from None
        raise
    if not completed:
        raise TimeoutError("WebView2 operation timed out")
    if getattr(task, "IsFaulted", False) and getattr(task, "Exception", None) is not None:
        raise RuntimeError(str(task.Exception.GetBaseException().Message))
    if getattr(task, "IsCanceled", False):
        raise RuntimeError("WebView2 operation was cancelled")
    try:
        return task.Result
    except AttributeError:  # non-generic Task
        return None
