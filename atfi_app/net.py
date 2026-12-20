"""Host-side HTTPS helpers (updater, model download, exclusion list).

Electron's ``net.fetch`` used Chromium's network stack, which trusts the
Windows certificate store, so it worked behind TLS-inspecting corporate
proxies. ``truststore`` gives Python the same behaviour. ``certifi`` is
kept as a fallback where truststore is unavailable.
"""

from __future__ import annotations

import hashlib
import logging
import ssl
import threading
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse

from .version import __version__

logger = logging.getLogger("atfi.net")

USER_AGENT = f"AtfiMemnu/{__version__} (+https://github.com/temasictfic/ATF-I-MEMNU-NEV)"

_ctx_lock = threading.Lock()
_ctx: ssl.SSLContext | None = None


def ssl_context() -> ssl.SSLContext:
    global _ctx
    with _ctx_lock:
        if _ctx is None:
            try:
                import truststore

                _ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            except Exception:  # noqa: BLE001
                import certifi

                _ctx = ssl.create_default_context(cafile=certifi.where())
        return _ctx


_DEFAULT_ALLOWED_SCHEMES = ("https", "http")


def validate_http_url(url: str, *, allowed_schemes: tuple[str, ...] = _DEFAULT_ALLOWED_SCHEMES) -> str:
    """Validate that ``url`` uses an allowed HTTP(S) scheme and has a hostname.

    Blocks non-HTTP schemes such as ``file://``, ``ftp://``, and ``data:`` that
    ``urllib.request.urlopen`` would otherwise accept.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in allowed_schemes:
        raise ValueError(f"Refusing URL with disallowed scheme {scheme!r}")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_schemes: tuple[str, ...]) -> None:
        super().__init__()
        self._allowed_schemes = allowed_schemes

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(req.full_url).scheme.lower() == "https" and urlparse(newurl).scheme.lower() != "https":
            raise ValueError(f"Refusing HTTPS redirect downgrade to {newurl!r}")
        validate_http_url(newurl, allowed_schemes=self._allowed_schemes)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    allowed_schemes: tuple[str, ...] = _DEFAULT_ALLOWED_SCHEMES,
):
    validate_http_url(url, allowed_schemes=allowed_schemes)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl_context()),
        _SafeRedirectHandler(allowed_schemes),
    )
    return opener.open(request, timeout=timeout)


def fetch_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    allowed_schemes: tuple[str, ...] = _DEFAULT_ALLOWED_SCHEMES,
    max_bytes: int = 10 * 1024 * 1024,
) -> str:
    with open_url(url, headers=headers, timeout=timeout, allowed_schemes=allowed_schemes) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"Response from {url} exceeded {max_bytes} bytes")
        return raw.decode(charset, errors="replace")


def fetch_text_conditional(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    allowed_schemes: tuple[str, ...] = _DEFAULT_ALLOWED_SCHEMES,
    max_bytes: int = 10 * 1024 * 1024,
) -> tuple[str | None, str | None, str | None]:
    """Fetch text with HTTP conditional headers (``If-None-Match`` / ``If-Modified-Since``).

    Returns ``(text, etag, last_modified)``. ``text`` is ``None`` when the
    server responds with ``304 Not Modified``.
    """
    req_headers = dict(headers or {})
    if etag:
        req_headers["If-None-Match"] = etag
    if last_modified:
        req_headers["If-Modified-Since"] = last_modified
    try:
        with open_url(url, headers=req_headers, timeout=timeout, allowed_schemes=allowed_schemes) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError(f"Response from {url} exceeded {max_bytes} bytes")
            return (
                raw.decode(charset, errors="replace"),
                resp.headers.get("ETag"),
                resp.headers.get("Last-Modified"),
            )
    except HTTPError as exc:
        if exc.code == 304:
            resp_etag = (exc.headers.get("ETag") if exc.headers else None) or etag
            resp_lm = (exc.headers.get("Last-Modified") if exc.headers else None) or last_modified
            exc.close()
            return (None, resp_etag, resp_lm)
        raise


class DownloadCancelled(Exception):
    pass


def download_file(
    url: str,
    dest: Path,
    *,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
    timeout: float = 60.0,
    allowed_schemes: tuple[str, ...] = _DEFAULT_ALLOWED_SCHEMES,
) -> Path:
    """Download ``url`` to ``dest`` via ``dest.part`` with resume and hash check.

    A partial file is resumed with an HTTP Range request when the server
    supports it. ``on_progress(received, total)`` is called as bytes arrive.
    The final file only appears at ``dest`` once fully downloaded and (when
    given) verified.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    offset = part.stat().st_size if part.exists() else 0
    if expected_size is not None and offset > expected_size:
        part.unlink()
        offset = 0

    # If the .part file already has all expected bytes (e.g. process exited
    # before rename), verify its hash directly instead of sending an invalid
    # Range request that triggers HTTP 416 and re-downloads from scratch.
    if expected_size is not None and offset == expected_size:
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled()
        if not expected_sha256 or sha256_file(part).lower() == expected_sha256.lower():
            if on_progress:
                on_progress(expected_size, expected_size)
            part.replace(dest)
            return dest
        part.unlink(missing_ok=True)
        offset = 0

    headers = {"Range": f"bytes={offset}-"} if offset else {}
    try:
        resp = open_url(url, headers=headers, timeout=timeout, allowed_schemes=allowed_schemes)
    except HTTPError as e:
        if e.code == 416 and offset:  # range not satisfiable: restart cleanly
            part.unlink(missing_ok=True)
            return download_file(
                url, dest, expected_sha256=expected_sha256, expected_size=expected_size,
                on_progress=on_progress, cancel=cancel, timeout=timeout,
                allowed_schemes=allowed_schemes,
            )
        raise

    with resp:
        if offset:
            content_range = resp.headers.get("Content-Range") or ""
            if resp.status != 206 or (content_range and not content_range.startswith(f"bytes {offset}-")):
                offset = 0  # server ignored Range or returned wrong range: start over
        total_header = resp.headers.get("Content-Length")
        try:
            header_total = (int(total_header) + offset) if total_header else 0
        except ValueError:
            header_total = 0
        total = expected_size or header_total
        mode = "ab" if offset else "wb"
        received = offset
        with open(part, mode) as fh:
            while True:
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled()
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                received += len(chunk)
                if on_progress:
                    on_progress(received, total)

    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()
    if expected_size is not None and part.stat().st_size != expected_size:
        raise OSError(f"Incomplete download of {dest.name}: {part.stat().st_size} of {expected_size} bytes")
    if expected_sha256:
        digest = sha256_file(part)
        if digest.lower() != expected_sha256.lower():
            part.unlink(missing_ok=True)
            raise OSError(f"Checksum mismatch for {dest.name}")
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled()
    part.replace(dest)
    return dest


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()
