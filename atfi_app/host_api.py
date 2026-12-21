"""HTTP surface of the desktop host (replaces Electron's ipcMain handlers).

Routes are mounted on the in-process backend app and are therefore
same-origin with the UI. The backend's LoopbackGuard requires the per-launch
token on every ``/__host/*`` request (``X-Atfi-Token``).

* ``POST /__host/rpc/{method}`` with body ``{"args": [...]}`` returns
  ``{"result": ...}``.
* ``GET  /__host/pdf?path=...`` reads a ``.pdf`` file (Electron ``pdf:read``).
* ``PUT  /__host/pdf?path=...`` writes a ``.pdf`` atomically (Electron ``pdf:write``).

The PDF bytes are streamed. Electron copied whole files through IPC as a
``Uint8Array``.

Handlers are plain ``def`` functions, so FastAPI runs them in its
threadpool. Blocking work (modal dialogs, network, disk, marshalling to the
WinForms UI thread) never stalls the server's event loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import anyio
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from . import paths
from .atomic_io import atomic_write_text
from .model_manager import ModelManager
from .platform_base import Platform
from .session_store import SessionStore
from .updater import Updater

logger = logging.getLogger("atfi.host")


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")

_EXTERNAL_SCHEMES = {"http", "https", "mailto"}


def _require_pdf_path(raw: str) -> Path:
    if not raw or not isinstance(raw, str):
        raise HTTPException(400, "path is required")
    path = Path(raw)
    if path.suffix.lower() != ".pdf":
        raise HTTPException(400, "only .pdf files are allowed")
    if not path.is_absolute():
        raise HTTPException(400, "path must be absolute")
    return path


def _locale_sort_key(text: str) -> tuple[str, str]:
    # Approximates JS `localeCompare` (Electron sorted with it): accent- and
    # case-insensitive first, then the raw string as a tiebreaker.
    base = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return (base.casefold(), text)


def open_with_system(target: str) -> None:
    if sys.platform == "win32":
        os.startfile(target)  # type: ignore[attr-defined]  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])  # noqa: S603, S607
    else:
        subprocess.Popen(["xdg-open", target])  # noqa: S603, S607


class HostServices:
    """Implementation of every ``hostAPI`` method in frontend/src/lib/host/bridge.ts."""

    def __init__(
        self,
        platform: Platform,
        *,
        session: SessionStore,
        updater: Updater,
        model: ModelManager,
        exclusion_model: ModelManager | None = None,
    ) -> None:
        self.platform = platform
        self.session = session
        self.updater = updater
        self.model = model
        self.exclusion_model = exclusion_model
        self._methods: dict[str, Callable[..., Any]] = {
            "selectDirectory": self.select_directory,
            "selectPdfs": self.select_pdfs,
            "showSaveAs": self.show_save_as,
            "listPdfsInDirectory": self.list_pdfs_in_directory,
            "takeDroppedPaths": self.take_dropped_paths,
            "openExternal": self.open_external,
            "openCacheFolder": self.open_cache_folder,
            "fetchExclusionList": self.fetch_exclusion_list,
            "openDevTools": self.platform.open_devtools,
            "focusMain": self.platform.focus_main,
            "clearScholarSession": self.clear_scholar_session,
            "saveSessionPdfs": self.session.save_current,
            "downloadUpdate": self.updater.download,
            "cancelUpdate": self.updater.cancel,
            "installUpdate": self.install_update,
            "getUpdateState": self.updater.state,
            "getModelStatus": self.model.status,
            "getExclusionModelStatus": self.get_exclusion_model_status,
            "retryModelDownload": self.retry_model_download,
            "webview.create": self.platform.webview_create,
            "webview.destroy": self.platform.webview_destroy,
            "webview.setBounds": self.platform.webview_set_bounds,
            "webview.call": self.platform.webview_call,
        }

    def dispatch(self, method: str, args: list[Any]) -> Any:
        fn = self._methods.get(method)
        if fn is None:
            raise HTTPException(404, f"unknown host method {method!r}")
        return fn(*args)

    # ---- dialogs -------------------------------------------------------------

    def select_directory(self, default_path: str | None = None) -> str | None:
        return self.platform.select_directory(default_path or None, "Select PDF Directory")

    def select_pdfs(self) -> list[str]:
        return list(self.platform.select_pdfs("Select PDF Files"))

    def show_save_as(self, options: dict[str, Any] | None = None) -> str | None:
        options = options or {}
        filters = options.get("filters") or [{"name": "PDF Files", "extensions": ["pdf"]}]
        return self.platform.save_as(
            options.get("title") or "Save PDF",
            options.get("defaultPath"),
            filters,
            options.get("buttonLabel"),
        )

    # ---- files ---------------------------------------------------------------

    def list_pdfs_in_directory(self, directory: str) -> list[str]:
        if not isinstance(directory, str) or not directory:
            return []
        base = Path(directory)
        if not base.is_dir():
            return []
        found = [str(p) for p in base.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"]
        return sorted(found, key=_locale_sort_key)

    def take_dropped_paths(self, count: int) -> list[str]:
        count = max(0, min(int(count), 1000))
        return self.platform.take_dropped_paths(count, timeout=3.0)

    # ---- shell ---------------------------------------------------------------

    def open_external(self, url: str) -> None:
        import webbrowser

        # Electron's shell.openExternal accepted any URL, including file:// and
        # custom protocol handlers. Only web/mail links are allowed now.
        scheme = urlparse(url or "").scheme.lower()
        if scheme not in _EXTERNAL_SCHEMES:
            raise HTTPException(400, f"refusing to open {scheme or 'empty'} URL")
        webbrowser.open(url)

    def open_cache_folder(self) -> dict[str, Any]:
        cache = paths.cache_dir()
        cache.mkdir(parents=True, exist_ok=True)
        try:
            open_with_system(str(cache))
            return {"ok": True, "path": str(cache), "error": None}
        except OSError as exc:
            return {"ok": False, "path": str(cache), "error": str(exc)}

    def fetch_exclusion_list(self, url: str, cache_only: bool = False) -> dict[str, Any]:
        if not isinstance(url, str) or not url:
            return {"text": None, "fromCache": False, "error": "No URL provided"}
        if not cache_only:
            from . import net

            try:
                net.validate_http_url(url, allowed_schemes=("https", "http"))
            except ValueError as exc:
                return {"text": None, "fromCache": False, "error": str(exc)}

        out_dir = paths.output_dir()
        cache_path = out_dir / "exclusion-cache.txt"
        meta_path = out_dir / "exclusion-cache.meta.json"

        cached_text: str | None = None
        try:
            if cache_path.is_file():
                cached_text = cache_path.read_text(encoding="utf-8")
        except OSError:
            cached_text = None

        meta: dict[str, Any] = {}
        try:
            if meta_path.is_file():
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
        except (OSError, ValueError):
            meta = {}

        cached_url = meta.get("url")
        same_url = cached_text is not None and cached_url == url
        cache_usable_on_error = cached_text is not None and (same_url or cached_url is None)
        fetched_at = meta.get("fetched_at")
        has_valid_ts = isinstance(fetched_at, (int, float)) and fetched_at > 0

        if cache_only:
            if cache_usable_on_error:
                res: dict[str, Any] = {"text": cached_text, "fromCache": True}
                if same_url and has_valid_ts:
                    res["lastUpdated"] = _iso_utc(float(fetched_at))
                return res
            return {"text": None, "fromCache": False}

        from . import net

        try:
            text, new_etag, new_last_modified = net.fetch_text_conditional(
                url,
                etag=meta.get("etag") if same_url and isinstance(meta.get("etag"), str) else None,
                last_modified=(
                    meta.get("last_modified")
                    if same_url and isinstance(meta.get("last_modified"), str)
                    else None
                ),
                headers={"Cache-Control": "no-cache"},
                timeout=20,
            )
        except Exception as exc:  # noqa: BLE001
            if cache_usable_on_error:
                res: dict[str, Any] = {
                    "text": cached_text,
                    "fromCache": True,
                    "error": f"Fetch failed, using cached version: {exc}",
                }
                if same_url and has_valid_ts:
                    res["lastUpdated"] = _iso_utc(float(fetched_at))
                return res
            return {"text": None, "fromCache": False, "error": f"Fetch failed and no cache available: {exc}"}

        now = time.time()
        new_meta = {
            "url": url,
            "fetched_at": now,
            "etag": new_etag,
            "last_modified": new_last_modified,
        }

        if text is None and cached_text is not None:
            # 304 Not Modified — keep existing cache file, refresh timestamp/metadata.
            try:
                atomic_write_text(meta_path, json.dumps(new_meta))
            except OSError:
                logger.warning("Could not write exclusion cache metadata", exc_info=True)
            return {
                "text": cached_text,
                "fromCache": False,
                "notModified": True,
                "lastUpdated": _iso_utc(now),
            }

        final_text = text if text is not None else ""
        try:
            if final_text != cached_text or not cache_path.is_file():
                atomic_write_text(cache_path, final_text)
            atomic_write_text(meta_path, json.dumps(new_meta))
        except OSError:
            logger.warning("Could not write exclusion cache", exc_info=True)
        return {
            "text": final_text,
            "fromCache": False,
            "lastUpdated": _iso_utc(now),
        }

    def clear_scholar_session(self) -> dict[str, bool]:
        self.platform.clear_scholar_session()
        return {"ok": True}

    def get_exclusion_model_status(self) -> dict[str, Any]:
        if self.exclusion_model is None:
            return {"state": "missing"}
        return self.exclusion_model.status()

    def retry_model_download(self) -> None:
        self.model.retry()
        if self.exclusion_model is not None:
            self.exclusion_model.retry()

    def install_update(self) -> None:
        if self.updater.schedule_install_on_quit(relaunch=True):
            self.platform.request_quit()


def _get_shutdown_event() -> asyncio.Event | None:
    try:
        from services.background_tasks import get_shutdown_event

        return get_shutdown_event()
    except Exception:  # noqa: BLE001
        return None


def build_router(services: HostServices) -> APIRouter:
    router = APIRouter(prefix="/__host", include_in_schema=False)

    @router.post("/rpc/{method}")
    async def rpc(method: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        args = (body or {}).get("args") or []
        if not isinstance(args, list):
            raise HTTPException(400, "args must be a list")
        shutdown_ev = _get_shutdown_event()
        if shutdown_ev is not None and shutdown_ev.is_set():
            raise HTTPException(503, "Host is shutting down")

        async def _dispatch() -> Any:
            return await anyio.to_thread.run_sync(
                services.dispatch, method, args, abandon_on_cancel=True
            )

        work = asyncio.create_task(_dispatch())
        shutdown_wait = (
            asyncio.create_task(shutdown_ev.wait()) if shutdown_ev is not None else None
        )
        try:
            if shutdown_wait is not None:
                done, _ = await asyncio.wait(
                    {work, shutdown_wait}, return_when=asyncio.FIRST_COMPLETED
                )
                if work not in done:
                    work.cancel()
                    try:
                        await work
                    except asyncio.CancelledError:
                        pass
                    raise HTTPException(503, "Host is shutting down")
                result = work.result()
            else:
                result = await work
            return {"result": result}
        except HTTPException:
            raise
        except TypeError as exc:
            raise HTTPException(400, f"bad arguments for {method}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("host.%s failed", method)
            raise HTTPException(500, str(exc)) from exc
        finally:
            if shutdown_wait is not None:
                if not shutdown_wait.done():
                    shutdown_wait.cancel()
                await asyncio.gather(shutdown_wait, return_exceptions=True)

    @router.get("/pdf")
    def read_pdf(path: str = Query(...)) -> FileResponse:
        target = _require_pdf_path(path)
        if not target.is_file():
            raise HTTPException(404, "file not found")
        return FileResponse(target, media_type="application/pdf", headers={"Cache-Control": "no-store"})

    @router.put("/pdf")
    async def write_pdf(request: Request, path: str = Query(...)) -> dict[str, bool]:
        target = _require_pdf_path(path)
        if not await asyncio.to_thread(target.parent.is_dir):
            raise HTTPException(400, "target directory does not exist")
        tmp: str | None = None
        fh = None
        try:
            fd, tmp = await asyncio.to_thread(
                tempfile.mkstemp, dir=target.parent, prefix=f".{target.stem}-", suffix=".pdf.tmp"
            )
            fh = os.fdopen(fd, "wb")
            async for chunk in request.stream():
                if chunk:
                    await asyncio.to_thread(fh.write, chunk)
            await asyncio.to_thread(fh.close)
            fh = None
            await asyncio.to_thread(os.replace, tmp, target)
            tmp = None
        except Exception as exc:
            if fh is not None:
                try:
                    await asyncio.to_thread(fh.close)
                except OSError:
                    pass
            if tmp is not None:
                Path(tmp).unlink(missing_ok=True)
            if isinstance(exc, PermissionError):
                raise HTTPException(403, f"cannot write {target}: {exc}") from exc
            raise
        return {"ok": True}

    return router
