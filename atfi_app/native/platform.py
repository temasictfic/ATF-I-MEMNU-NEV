"""The desktop window: pywebview + the system WebView2 runtime.

``WebView2Platform.run`` replaces Electron's ``BrowserWindow`` and the
main-process IPC wiring. The main view loads the UI from the in-process
backend (``http://127.0.0.1:<port>/``) and is locked down to match the
Electron window, whose application menu was hidden:

* no browser accelerators (reload/print/find/zoom shortcuts),
* no zoom, pinch-zoom or swipe navigation,
* no default context menu,
* navigation restricted to the app origin; anything else opens in the
  system browser.

DevTools stay available on F12 / Ctrl+Shift+I, as in Electron (the page
handles the keys and calls ``openDevTools``).

The CLR-dependent modules are imported inside pywebview's ``before_show``
callback, which runs on the WinForms UI thread once pywebview has loaded
the CLR and the WebView2 assemblies.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
import webbrowser
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..events import HostEvents
from ..window_placement import Placement, Rect, WindowStateStore, compute_placement

logger = logging.getLogger("atfi.native")

_SMOKE_TIMEOUT_S = 120
_SW_RESTORE = 9


def _bring_form_to_front(form: Any, *, winforms: Any, user32: Any) -> None:
    """Raise ``form`` and restore it only when minimized, preserving maximized state.

    Setting ``form.WindowState = FormWindowState.Normal`` on a minimized window
    that was previously maximized un-maximizes it and shrinks it back to its
    normal bounds. Calling Win32 ``ShowWindow(hwnd, SW_RESTORE)`` only while
    minimized honours Windows' ``WPF_RESTORETOMAXIMIZED`` flag so a minimized
    maximized window comes back maximized, while a visible maximized window is
    left untouched.
    """
    hwnd = ctypes.c_void_p(int(form.Handle.ToInt64()))
    if user32.IsIconic(hwnd) or form.WindowState == winforms.FormWindowState.Minimized:
        user32.ShowWindow(hwnd, _SW_RESTORE)
    if not form.Visible:
        form.Show()
    user32.SetForegroundWindow(hwnd)
    form.Activate()


_DROP_TTL_S = 30.0


class _DropQueue:
    """Paths of files dropped on the page, handed over by WebView2.

    The page posts ``"FilesDropped"`` with the File objects attached
    (``postMessageWithAdditionalObjects``), then asks for the paths over
    HTTP. The two travel on different channels, so the request waits
    (bounded) until the paths have arrived. Entries expire after
    ``_DROP_TTL_S`` seconds so an abandoned drop cannot leak into a later one.
    """

    def __init__(self, ttl_s: float = _DROP_TTL_S) -> None:
        self._paths: deque[tuple[float, str]] = deque()
        self._ttl_s = ttl_s
        self._cond = threading.Condition()

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._ttl_s
        while self._paths and self._paths[0][0] < cutoff:
            self._paths.popleft()

    def push(self, paths: list[str]) -> None:
        now = time.monotonic()
        with self._cond:
            self._prune_locked(now)
            for p in paths:
                self._paths.append((now, p))
            self._cond.notify_all()

    def take(self, count: int, timeout: float) -> list[str]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                now = time.monotonic()
                self._prune_locked(now)
                if len(self._paths) >= count:
                    break
                remaining = deadline - now
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            self._prune_locked(time.monotonic())
            n = min(count, len(self._paths))
            return [self._paths.popleft()[1] for _ in range(n)]


class WebView2Platform:
    mode = "webview2"

    def __init__(self, *, events: HostEvents, smoke_test_path: str | None = None) -> None:
        self.events = events
        self._smoke_path = smoke_test_path
        self._window: Any = None
        self._form: Any = None
        self._main_ctrl: Any = None
        self._ui: Any = None
        self._guests: Any = None
        self._origin_parts: tuple[str, str] = ("", "")
        self._core_ready = threading.Event()
        self._core_error: str | None = None
        self._drops = _DropQueue()
        self._exit_code = 0
        self._on_shown: Callable[[], None] | None = None
        self._on_ready: Callable[[], None] | None = None
        self._window_store: WindowStateStore | None = None
        self._placement: Placement | None = None
        self._browser_lost = False
        self._quit_requested = False
        self.restart_requested = False  # read by app.main after the window closes

    # ---- lifecycle -------------------------------------------------------------

    def run(
        self,
        *,
        url: str,
        title: str,
        icon: Path,
        storage_path: Path,
        on_shown: Callable[[], None] | None = None,
        on_ready: Callable[[], None] | None = None,
        window_state_path: Path | None = None,
    ) -> int:
        import webview  # pywebview

        parsed_origin = urlparse(url)
        self._origin_parts = (parsed_origin.scheme.lower(), parsed_origin.netloc.lower())
        self._on_shown = on_shown
        self._on_ready = on_ready
        self._window_store = WindowStateStore(window_state_path) if window_state_path else None
        storage_path.mkdir(parents=True, exist_ok=True)
        # We handle external links ourselves in NewWindowRequested /
        # NavigationStarting with a strict scheme allowlist instead of letting
        # pywebview pass arbitrary URIs (e.g. file://) to webbrowser.open().
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
        webview.settings["ALLOW_DOWNLOADS"] = False

        window = webview.create_window(
            title,
            url=url,
            width=1400,
            height=900,
            min_size=(1000, 700),
            background_color="#FFFFFF",
            text_select=True,  # pywebview disables text selection by default
            zoomable=False,
        )
        self._window = window
        window.events.before_show += self._on_before_show
        window.events.shown += self._on_window_shown
        if self._quit_requested:
            return self._exit_code
        webview.start(
            gui="edgechromium",
            private_mode=False,
            storage_path=str(storage_path),
            icon=str(icon) if icon.exists() else None,
            debug=False,
        )
        return self._exit_code

    def _on_before_show(self, window: Any) -> None:
        # UI thread; the CLR and WebView2 assemblies are loaded now.
        from .ui_thread import UiThread

        self._form = window.native
        self._main_ctrl = self._form.browser.webview
        self._ui = UiThread(self._form)
        self._main_ctrl.CoreWebView2InitializationCompleted += self._on_main_core_ready
        try:
            self._apply_placement()
        except Exception:  # noqa: BLE001  (never block startup on window geometry)
            logger.exception("could not place the window")
        self._form.Shown += self._on_form_shown
        self._form.FormClosing += self._on_form_closing

    # ---- window size and position (UI thread) --------------------------------

    def _screen_work_areas(self) -> tuple[list[Rect], Rect]:
        import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

        def rect(r: Any) -> Rect:
            return Rect(int(r.X), int(r.Y), int(r.Width), int(r.Height))

        areas = [rect(screen.WorkingArea) for screen in WinForms.Screen.AllScreens]
        return areas, rect(WinForms.Screen.PrimaryScreen.WorkingArea)

    def _apply_placement(self) -> None:
        """Open at the remembered size and position, kept on a screen.

        pywebview sizes the window as 1400×900 logical pixels times the display
        scale (minimum 1000×700) without looking at the screen, which at
        125-150 % is larger than a laptop screen.
        """
        import System.Windows.Forms as WinForms  # type: ignore[import-not-found]
        from System.Drawing import Rectangle, Size  # type: ignore[import-not-found]

        form = self._form
        saved = self._window_store.load() if self._window_store else None
        areas, primary = self._screen_work_areas()
        try:
            scale = float(form._scale)  # pywebview: DPI of the window / 96
        except Exception:  # noqa: BLE001
            scale = 1.0
        placement = compute_placement(saved, areas, primary, scale)
        b = placement.bounds
        form.StartPosition = WinForms.FormStartPosition.Manual
        form.MinimumSize = Size(placement.min_width, placement.min_height)
        form.Bounds = Rectangle(b.x, b.y, b.width, b.height)
        if placement.maximized:
            form.WindowState = WinForms.FormWindowState.Maximized
        self._placement = placement
        logger.info("window placement %s (scale %.2f, saved=%s)", placement, scale, saved is not None)

    def _on_form_shown(self, sender: Any, args: Any) -> None:
        # WinForms DPI auto-scaling can resize the form once more while it is
        # shown; put it back where it was placed.
        import System.Windows.Forms as WinForms  # type: ignore[import-not-found]
        from System.Drawing import Rectangle  # type: ignore[import-not-found]

        placement = self._placement
        form = self._form
        if placement is None or form.WindowState != WinForms.FormWindowState.Normal:
            return
        b = placement.bounds
        current = form.Bounds
        if (current.X, current.Y, current.Width, current.Height) != (b.x, b.y, b.width, b.height):
            logger.info("window resized while showing (%s); restoring %s", current, b)
            form.Bounds = Rectangle(b.x, b.y, b.width, b.height)

    def _on_form_closing(self, sender: Any, args: Any) -> None:
        import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

        if getattr(args, "Cancel", False) or self._window_store is None:
            return
        try:
            form = self._form
            state = form.WindowState
            r = form.Bounds if state == WinForms.FormWindowState.Normal else form.RestoreBounds
            if int(r.Width) > 0 and int(r.Height) > 0:
                self._window_store.save(
                    Rect(int(r.X), int(r.Y), int(r.Width), int(r.Height)),
                    maximized=state == WinForms.FormWindowState.Maximized,
                )
        except Exception:  # noqa: BLE001
            logger.exception("could not save the window position")

    def _on_window_shown(self) -> None:
        if self._quit_requested:
            self.request_quit()
            return
        if self._on_shown is not None:
            self._on_shown()
        if self._smoke_path:
            threading.Thread(target=self._run_smoke_test, name="smoke-test", daemon=True).start()

    def _on_main_core_ready(self, sender: Any, args: Any) -> None:
        if not args.IsSuccess:
            err = str(args.InitializationException)
            logger.error("WebView2 failed to initialize: %s", err)
            self._core_error = f"WebView2 initialization failed: {err}"
            self._core_ready.set()
            self._exit_code = 1
            self.show_error(
                "WebView2",
                "The Microsoft Edge WebView2 Runtime could not be started.\n\n"
                f"{err}\n\n"
                "Install it from https://go.microsoft.com/fwlink/p/?LinkId=2124703 and restart the app.",
            )
            self.request_quit()
            return
        from Microsoft.Web.WebView2.Core import CoreWebView2WebResourceContext  # type: ignore[import-not-found]

        from .guest_view import GuestViewManager

        core = self._main_ctrl.CoreWebView2
        settings = core.Settings
        for name, value in (
            ("AreBrowserAcceleratorKeysEnabled", False),
            ("AreDefaultContextMenusEnabled", False),
            ("AreDevToolsEnabled", True),
            ("IsZoomControlEnabled", False),
            ("IsPinchZoomEnabled", False),
            ("IsSwipeNavigationEnabled", False),
            ("IsStatusBarEnabled", False),
            ("IsGeneralAutofillEnabled", False),
            ("IsPasswordAutosaveEnabled", False),
        ):
            try:
                setattr(settings, name, value)
            except Exception:  # noqa: BLE001  (older runtimes lack some settings)
                logger.debug("WebView2 setting %s unavailable", name)

        # pywebview routes *every* request and response of the main view through
        # Python on the WinForms UI thread. Nothing here uses those events, so
        # drop the filter and detach pywebview's request/response/new-window
        # callbacks so REST/RPC traffic stays off the UI thread and external
        # popups go through our scheme-checked handler below.
        try:
            core.RemoveWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All)
        except Exception:  # noqa: BLE001
            logger.debug("could not remove pywebview resource filter", exc_info=True)
        browser = getattr(self._form, "browser", None)
        if browser is not None:
            for event_name, handler_name in (
                ("WebResourceRequested", "on_web_resource_request"),
                ("WebResourceResponseReceived", "on_web_resource_response"),
                ("NewWindowRequested", "on_new_window_request"),
            ):
                handler = getattr(browser, handler_name, None)
                if handler is None:
                    continue
                try:
                    event = getattr(core, event_name)
                    event -= handler
                except Exception:  # noqa: BLE001
                    logger.debug("could not detach pywebview %s", event_name, exc_info=True)

        core.NavigationStarting += self._on_main_navigation_starting
        core.NewWindowRequested += self._on_main_new_window_requested
        core.DocumentTitleChanged += self._on_title_changed
        core.WebMessageReceived += self._on_main_web_message
        core.ProcessFailed += self._on_process_failed

        self._guests = GuestViewManager(self._form, self._main_ctrl, self.events, self._ui)
        self._core_ready.set()
        if self._on_ready is not None:
            try:
                self._on_ready()
            except Exception:  # noqa: BLE001
                logger.exception("on_ready callback failed")

    # ---- main view event handlers (UI thread) --------------------------------

    @staticmethod
    def _is_safe_external_uri(uri: str) -> bool:
        try:
            parsed = urlparse(uri)
        except ValueError:
            return False
        scheme = parsed.scheme.lower()
        if scheme in ("http", "https"):
            return bool(parsed.hostname)
        if scheme == "mailto":
            return bool(parsed.path or parsed.netloc)
        return False

    def _is_same_origin(self, uri: str) -> bool:
        if uri == "about:blank":
            return True
        try:
            parsed = urlparse(uri)
        except ValueError:
            return False
        return (parsed.scheme.lower(), parsed.netloc.lower()) == self._origin_parts

    def _on_main_navigation_starting(self, sender: Any, args: Any) -> None:
        uri = str(args.Uri)
        if self._is_same_origin(uri):
            return
        args.Cancel = True
        if self._is_safe_external_uri(uri):
            webbrowser.open(uri)

    def _on_main_new_window_requested(self, sender: Any, args: Any) -> None:
        uri = str(args.Uri)
        args.Handled = True
        if self._is_safe_external_uri(uri):
            webbrowser.open(uri)

    def _on_title_changed(self, sender: Any, args: Any) -> None:
        title = str(self._main_ctrl.CoreWebView2.DocumentTitle or "")
        if title:
            self._form.Text = title

    def _on_main_web_message(self, sender: Any, args: Any) -> None:
        try:
            if args.TryGetWebMessageAsString() != "FilesDropped":
                return
        except Exception:  # noqa: BLE001  (JSON, not a string)
            return
        paths: list[str] = []
        objects = args.AdditionalObjects
        if objects is not None:
            for obj in objects:
                path = getattr(obj, "Path", None)
                if path:
                    paths.append(str(path))
        self._drops.push(paths)

    def _on_process_failed(self, sender: Any, args: Any) -> None:
        kind = str(args.ProcessFailedKind)
        logger.error("WebView2 process failed: %s", kind)
        if "BrowserProcessExited" in kind:
            # The browser process hosts every view. Its controllers are dead
            # (CoreWebView2 is None) and cannot be reloaded; the window stays
            # black until the app is restarted.
            if not self._browser_lost:
                self._browser_lost = True
                self._ui.post(self._offer_restart)
            return
        if "RenderProcessExited" in kind:
            try:
                self._main_ctrl.CoreWebView2.Reload()
            except Exception:  # noqa: BLE001
                logger.exception("Reload after process failure failed")

    def _offer_restart(self) -> None:
        MB_YESNO, MB_ICONERROR, IDYES = 0x4, 0x10, 6
        message = (
            "Uygulamanın tarayıcı bileşeni beklenmedik şekilde kapandı.\n"
            "Uygulama yeniden başlatılsın mı? (Hayır: uygulama kapanır)\n\n"
            "The app's browser component stopped unexpectedly.\n"
            "Restart the app now? (No closes it)"
        )
        try:
            owner = ctypes.c_void_p(int(self._form.Handle.ToInt64()))
        except Exception:  # noqa: BLE001
            owner = None
        answer = ctypes.windll.user32.MessageBoxW(owner, message, "Atf-ı Memnu", MB_YESNO | MB_ICONERROR)
        self.restart_requested = answer == IDYES
        logger.info("Browser process lost; restart %s", "requested" if self.restart_requested else "declined")
        self._form.Close()

    # ---- Platform API (worker threads) ---------------------------------------

    def _wait_ready(self) -> None:
        if not self._core_ready.wait(60):
            raise RuntimeError("WebView2 is not ready")
        if self._core_error:
            raise RuntimeError(self._core_error)

    def select_directory(self, default_path: str | None, title: str) -> str | None:
        from . import dialogs

        self._wait_ready()
        return self._ui.invoke(lambda: dialogs.select_directory(self._form, default_path, title))

    def select_pdfs(self, title: str) -> list[str]:
        from . import dialogs

        self._wait_ready()
        return self._ui.invoke(lambda: dialogs.select_pdfs(self._form, title))

    def save_as(self, title, default_path, filters, button_label):  # noqa: ANN001
        from . import dialogs

        self._wait_ready()
        return self._ui.invoke(lambda: dialogs.save_as(self._form, title, default_path, filters))

    def take_dropped_paths(self, count: int, timeout: float) -> list[str]:
        return self._drops.take(count, timeout)

    def open_devtools(self) -> None:
        self._wait_ready()
        self._ui.post(lambda: self._main_ctrl.CoreWebView2.OpenDevToolsWindow())

    def focus_main(self) -> None:
        if self._ui is not None and self._guests is not None:
            self._ui.post(self._guests.focus_main)

    def clear_scholar_session(self) -> None:
        self._wait_ready()
        self._guests.clear_scholar_session()

    def webview_create(self, view_id: str, options: dict[str, Any]) -> None:
        self._wait_ready()
        self._guests.create(view_id, options)

    def webview_destroy(self, view_id: str) -> None:
        if self._guests is not None:
            self._guests.destroy(view_id)

    def webview_set_bounds(self, view_id: str, bounds: dict[str, Any]) -> None:
        if self._guests is not None:
            self._guests.set_bounds(view_id, bounds)

    def webview_call(self, view_id: str, method: str, args: list[Any]) -> Any:
        self._wait_ready()
        return self._guests.call(view_id, method, args)

    def request_quit(self) -> None:
        self._quit_requested = True
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:  # noqa: BLE001
                logger.debug("request_quit before window ready", exc_info=True)

    def activate_window(self) -> None:
        if self._ui is None or self._form is None:
            return

        def bring_to_front() -> None:
            import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

            _bring_form_to_front(self._form, winforms=WinForms, user32=ctypes.windll.user32)

        self._ui.post(bring_to_front)

    def show_error(self, title: str, message: str) -> None:
        if self._smoke_path:
            # Never block headless CI on a modal Win32 dialog.
            logger.error("%s: %s", title, message)
            print(f"{title}: {message}", file=sys.stderr)
            return
        # Plain Win32 message box: works before pywebview/CLR are loaded.
        MB_ICONERROR = 0x10
        ctypes.windll.user32.MessageBoxW(None, message, title, MB_ICONERROR)

    # ---- CI smoke test ---------------------------------------------------------

    def _run_smoke_test(self) -> None:
        """--smoke-test: assert the UI mounted, the guest-view glue works, screenshot, exit."""
        deadline = time.monotonic() + _SMOKE_TIMEOUT_S
        try:
            self._wait_ready()
            while time.monotonic() < deadline:
                mounted = self._window.evaluate_js(
                    "(() => { const a = document.getElementById('app'); return !!a && a.children.length > 0 })()"
                )
                if mounted:
                    break
                time.sleep(0.2)
            else:
                raise TimeoutError("UI did not mount")

            self._check_window_on_screen()
            self._capture_screenshot(Path(self._smoke_path))

            # VerificationPage (and its hidden Scholar guest view) is lazy-mounted
            # on first visit to keep cold startup fast; switch to it now so the
            # smoke test exercises both lazy tab loading and the native guest path.
            self._window.evaluate_js(
                "(() => { document.querySelector('[data-tab=\"verification\"]')?.click(); return true })()"
            )
            while time.monotonic() < deadline:
                if self._guests is not None and self._guests.views:
                    break
                time.sleep(0.2)
            else:
                raise TimeoutError("Hidden Scholar view did not come up")

            # Exercise the native guest path the Scholar scanner depends on.
            view_id = next(iter(self._guests.views))
            value = self._guests.call(
                view_id, "executeJavaScript", ["(async () => { await new Promise(r => setTimeout(r, 50)); return 6 * 7 })()"]
            )
            if value != 42:
                raise AssertionError(f"guest executeJavaScript returned {value!r}")

            logger.info("Smoke test passed")
            self._exit_code = 0
        except Exception:  # noqa: BLE001
            logger.exception("Smoke test failed")
            self._exit_code = 1
        finally:
            self.request_quit()

    def _check_window_on_screen(self) -> None:
        def measure() -> tuple[Any, Any, bool]:
            import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

            maximized = self._form.WindowState == WinForms.FormWindowState.Maximized
            # Maximized WinForms windows include an ~8-9 px invisible DWM resize
            # frame outside WorkingArea; validate RestoreBounds instead.
            bounds = self._form.RestoreBounds if maximized else self._form.Bounds
            return bounds, WinForms.Screen.FromControl(self._form).WorkingArea, maximized

        bounds, area, maximized = self._ui.invoke(measure)
        logger.info("window bounds %s (maximized=%s), screen working area %s", bounds, maximized, area)
        if not (
            bounds.X >= area.X
            and bounds.Y >= area.Y
            and bounds.X + bounds.Width <= area.X + area.Width
            and bounds.Y + bounds.Height <= area.Y + area.Height
        ):
            raise AssertionError(f"window {bounds} is not inside the screen working area {area}")

    def _capture_screenshot(self, target: Path) -> None:
        from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat  # type: ignore[import-not-found]
        from System.IO import FileMode, FileStream  # type: ignore[import-not-found]

        from .ui_thread import wait_task

        target.parent.mkdir(parents=True, exist_ok=True)
        holder: dict[str, Any] = {}

        def start() -> Any:
            holder["fs"] = FileStream(os.fspath(target), FileMode.Create)
            return self._main_ctrl.CoreWebView2.CapturePreviewAsync(
                CoreWebView2CapturePreviewImageFormat.Png, holder["fs"]
            )

        task = self._ui.invoke(start)
        try:
            wait_task(task, 30)
        finally:
            self._ui.invoke(lambda: holder["fs"].Close())
