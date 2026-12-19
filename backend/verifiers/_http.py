"""Shared aiohttp session for verifier HTTP calls.

Verifiers historically opened a fresh `aiohttp.ClientSession` on every call,
which defeats TCP connection pooling and repeats the TLS handshake for every
citation. This module exposes a single lazily-created session that is reused
across calls, and a shutdown hook the FastAPI app can wire into lifespan.
"""

import asyncio
import contextvars
import errno
import functools
import hashlib
import math
import re
import socket
import ssl
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

import aiohttp
from scrapers.rate_limiter import rate_limiter
from services.search_settings import get_polite_pool_email

T = TypeVar("T")

_session: aiohttp.ClientSession | None = None


@functools.lru_cache(maxsize=1)
def create_ssl_context() -> ssl.SSLContext:
    """Build an SSL context that trusts both OS and certifi CA certificates.

    Cached: building it loads the whole OS store plus the certifi bundle,
    and it used to be rebuilt on the event loop for every URL-liveness check
    and OpenAIRE token exchange. SSL contexts are safe to share.

    Corporate proxies with TLS inspection inject their own root CA into the
    Windows certificate store.  The bundled certifi bundle doesn't include
    those, so ``aiohttp`` raises ``SSLCertVerificationError``.  Loading the
    OS store *first* (via ``ssl.create_default_context()``) and then layering
    the certifi bundle on top covers both vanilla installs and corporate
    environments without weakening security.
    """
    ctx = ssl.create_default_context()  # loads OS CA store
    try:
        import certifi

        ctx.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    return ctx


class RateLimitedError(Exception):
    """Raised when an upstream API returns HTTP 429.

    Carries the host and the server-advertised retry-after (in seconds)
    so the orchestrator can surface a distinct UI state and the rate
    limiter can park the host until the window elapses.
    """

    def __init__(self, host: str, retry_after: float | None = None, status: int = 429):
        self.host = host
        self.retry_after = retry_after
        self.status = status
        msg = f"{host} returned {status}"
        if retry_after is not None:
            msg += f" (retry-after {retry_after:.0f}s)"
        super().__init__(msg)


class UnauthorizedError(Exception):
    """Raised when an upstream API rejects the caller's credentials or IP.

    Distinct from RateLimitedError because the remediation is different —
    register an allowlist entry / fix the API key, not back off and retry.
    BASE in particular returns HTTP 200 with a JSON ``error`` body for IP
    denials, so verifiers may need to inspect the response body, not just
    the status code, before raising this.
    """

    def __init__(self, host: str, detail: str = "", status: int | None = None):
        self.host = host
        self.detail = detail
        self.status = status
        msg = f"{host} unauthorized"
        if status is not None:
            msg += f" (HTTP {status})"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)


_unauthorized_cooldowns: dict[str, tuple[str, float]] = {}


def _credential_fingerprint(credential: str) -> str:
    return hashlib.sha256(credential.encode("utf-8")).hexdigest()[:16]


def check_unauthorized_cooldown(
    host: str, credential: str | None, detail: str
) -> None:
    """Fail fast if ``credential`` was recently rejected by ``host``.

    Bound to a fingerprint of ``credential`` so updating the API key or
    rotating an access token in Settings heals immediately instead of
    staying locked out for the full cooldown window.
    """
    if not credential:
        return
    entry = _unauthorized_cooldowns.get(host)
    if entry is None:
        return
    fp, until = entry
    if fp != _credential_fingerprint(credential) or time.monotonic() >= until:
        _unauthorized_cooldowns.pop(host, None)
        return
    raise UnauthorizedError(host, detail=detail)


def record_unauthorized_cooldown(
    host: str, credential: str | None, cooldown_seconds: float = 3600.0
) -> None:
    """Suppress repeat outbound requests for ``host`` using ``credential``."""
    if not credential or cooldown_seconds <= 0:
        return
    _unauthorized_cooldowns[host] = (
        _credential_fingerprint(credential),
        time.monotonic() + cooldown_seconds,
    )


class UpstreamError(Exception):
    """Raised when an upstream API returns a 5xx, an unexpected 4xx, or a
    malformed body. Falls through to the orchestrator's generic ``except
    Exception`` clause and surfaces as ``db_status: "error"`` — distinct
    from a real ``no_match`` so users can tell "DB had a hiccup" apart
    from "DB doesn't have this paper".

    401/403/404/429 are intentionally NOT raised through this — they have
    their own typed exceptions or legitimate ``no_match`` semantics.
    """

    def __init__(self, host: str, status: int | None, detail: str = ""):
        self.host = host
        self.status = status
        self.detail = detail
        msg = f"{host} returned"
        if status is not None:
            msg += f" HTTP {status}"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)


def raise_for_unexpected_status(host: str, resp: aiohttp.ClientResponse) -> None:
    """Raise ``UpstreamError`` for 5xx and unexpected 4xx responses.

    Skips 404 (legitimate "not found" → silent ``no_match``) and 429 (already
    raised as ``RateLimitedError`` by ``check_rate_limit`` upstream).
    Call this immediately after ``check_rate_limit`` and any keyed
    ``UnauthorizedError`` check, before the verifier's
    ``if resp.status != 200: return None`` fallthrough — only 404 should
    reach the silent path now, while anonymous/WAF 401/403 surface as
    ``UpstreamError`` instead of silently returning ``no_match``.
    """
    status = resp.status
    if status in (200, 404, 429):
        return
    if 500 <= status < 600:
        raise UpstreamError(host, status, "server error")
    if status == 401:
        raise UpstreamError(host, status, "unauthorized")
    if status == 403:
        raise UpstreamError(host, status, "forbidden")
    if 400 <= status < 500:
        raise UpstreamError(host, status, "bad request")


def strip_phrase_chars(s: str) -> str:
    """Strip characters that break a quoted-phrase query.

    Used by verifiers (BASE Solr, WoS Clarivate) that interpolate the title
    into ``field:"<title>"``. Inside a quoted phrase, only ``"`` and ``\\``
    are syntactically dangerous — other Solr/WoS operators lose their
    special meaning. Whitespace is collapsed for tidier query strings.
    """
    if not s:
        return ""
    cleaned = s.replace("\\", " ").replace('"', " ")
    return " ".join(cleaned.split())


# Chars that break a *bare* (unquoted) Lucene/CQL query value: grouping that
# must balance, field separator, escape, boost/fuzz operators, phrase delim
# and the boolean ``!``. Chars deliberately left in: ``+ - * ? / & |`` —
# they're either common in legitimate titles ("real-time", "I/O") or are
# only operator-meaningful when prefixing a term, so leaving them avoids
# mangling matches.
_LUCENE_DANGER_CHARS = set('()[]{}^~:\\"!')


def strip_lucene_special(s: str) -> str:
    """Strip Lucene/CQL syntax characters from a bare-query value.

    Used by verifiers (currently OpenAIRE Graph v2) that pass the title
    straight into a Lucene-backed filter without wrapping it in a quoted
    phrase. An unbalanced ``(`` is the most common offender and surfaces
    as HTTP 400 from the upstream parser.
    """
    if not s:
        return ""
    cleaned = "".join(" " if c in _LUCENE_DANGER_CHARS else c for c in s)
    return " ".join(cleaned.split())


def strip_pubmed_field_chars(s: str) -> str:
    """Strip ``[`` and ``]`` so PubMed's ``[Field]`` tag syntax can't be
    hijacked by a title containing brackets.

    PubMed's ESearch builds queries like ``<title>[Title]`` — a title with
    brackets ("Hidden Markov [Models] ...") would surface ``[Models]`` as
    an unknown field tag, returning HTTP 400 or empty results.
    """
    if not s:
        return ""
    return " ".join(s.replace("[", " ").replace("]", " ").split())


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header. Accepts delta-seconds or HTTP-date."""
    if not value:
        return None
    value = value.strip()
    try:
        parsed = float(value)
        if math.isfinite(parsed):
            return max(0.0, parsed)
        return None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delta) if math.isfinite(delta) else None


_parse_retry_after = parse_retry_after


def check_parked_url(url: str) -> None:
    """Fail fast if the URL's host is currently parked by the rate limiter.

    Called at the top of each verifier request site. If an earlier 429
    parked this host, we raise ``RateLimitedError`` immediately with the
    remaining cooldown — no network round-trip, no extra 429, no waiting.
    The orchestrator turns that into a ``rate_limited`` UI state and the
    per-DB search for this source ends in milliseconds instead of burning
    the whole ``search_timeout`` asleep inside a rate limiter.
    """
    host = urlparse(url).hostname
    if not host:
        return
    remaining = rate_limiter.parked_remaining(host)
    if remaining > 0:
        raise RateLimitedError(host, retry_after=remaining, status=429)


def check_rate_limit(resp: aiohttp.ClientResponse, *, host: str | None = None) -> None:
    """Raise ``RateLimitedError`` if the response is a 429.

    Also parks the host in the shared rate limiter so subsequent requests back
    off for the server-advertised window (or a 10 s default when Retry-After
    is absent).
    """
    if resp.status != 429:
        return
    effective_host = host or resp.url.host or ""
    retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
    park_seconds = min(retry_after if retry_after is not None else 10.0, 900.0)
    if effective_host:
        rate_limiter.park(effective_host, park_seconds)
    raise RateLimitedError(effective_host, park_seconds, status=resp.status)


@functools.lru_cache(maxsize=1)
def _get_app_version() -> str:
    """Resolve the current app version from ``atfi_app.version`` (single source of truth)."""
    try:
        from atfi_app.version import __version__

        if __version__:
            return __version__
    except Exception:  # noqa: BLE001
        pass
    try:
        version_file = Path(__file__).resolve().parents[2] / "atfi_app" / "version.py"
        match = re.search(
            r'^__version__\s*=\s*["\']([^"\']+)["\']',
            version_file.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if match:
            return match.group(1)
    except Exception:  # noqa: BLE001
        pass
    return "0.0.0"


def build_headers() -> dict[str, str]:
    """Return a polite-pool User-Agent header.

    Identifying the client by mailto when configured lets API operators
    contact us if a verifier misbehaves and reduces the chance of
    soft-blocks during traffic spikes — both arXiv ToS and government
    APIs (TRDizin) treat default aiohttp UAs as suspicious bot traffic.
    """
    version = _get_app_version()
    email = get_polite_pool_email()
    if email:
        ua = f"AtfiMemnu/{version} (Reference Search and Verification; mailto:{email})"
    else:
        ua = f"AtfiMemnu/{version} (Reference Search and Verification)"
    return {"User-Agent": ua}


async def read_json_dict(host: str, resp: aiohttp.ClientResponse) -> dict[str, Any]:
    """Decode a JSON object response, promoting malformed payloads to ``UpstreamError``."""
    try:
        data = await resp.json(content_type=None)
    except (aiohttp.ContentTypeError, ValueError) as exc:
        raise UpstreamError(host, resp.status, f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise UpstreamError(host, resp.status, f"unexpected JSON payload type: {type(data).__name__}")
    return data


async def acquire_or_rate_limited(
    host: str, max_wait: float, *, rate: float | None = None
) -> None:
    """Acquire a rate-limit slot or fail fast as ``RateLimitedError``.

    Wraps ``rate_limiter.acquire(host)`` in ``asyncio.wait_for(max_wait)``.
    When the inter-request pacing queue is so deep that the wait would
    exceed ``max_wait`` seconds, raise ``RateLimitedError`` so the
    orchestrator paints a ``rate_limited`` dot instead of burning the
    full search-timeout asleep and emitting a misleading ``timeout``.
    Re-checks park state after ``acquire()`` so queued siblings fail fast
    if an earlier request parked the host while they were sleeping.
    """
    remaining = rate_limiter.parked_remaining(host)
    if remaining > 0:
        raise RateLimitedError(host, retry_after=remaining, status=429)
    try:
        await asyncio.wait_for(rate_limiter.acquire(host, rate=rate), timeout=max_wait)
    except asyncio.TimeoutError:
        raise RateLimitedError(host, retry_after=max_wait, status=429) from None
    remaining = rate_limiter.parked_remaining(host)
    if remaining > 0:
        raise RateLimitedError(host, retry_after=remaining, status=429)


_DEFAULT_MAX_429_RETRIES = 2
_DEFAULT_RETRY_429_BASE_DELAY_SECONDS = 1.1
_DEFAULT_MAX_INLINE_RETRY_AFTER_SECONDS = 4.0
_DEFAULT_MIN_RETRY_HTTP_BUDGET_SECONDS = 1.5
_DEFAULT_429_PARK_SECONDS = 10.0
_DEFAULT_MAX_CONN_RETRIES = 1
_TRANSIENT_CONN_RETRY_DELAY_SECONDS = 0.3

# Windows socket/IOCP error codes that aiohttp wraps in ClientConnectorError /
# ClientOSError (whose errno on Windows is often EINVAL=22 rather than a
# descriptive POSIX code):
# - 121 (ERROR_SEM_TIMEOUT): "The semaphore timeout period has expired"
# - 10060 (WSAETIMEDOUT): Winsock connection timed out
_WIN_TIMEOUT_ERRORS = frozenset({121, 10060})
_POSIX_TIMEOUT_ERRNOS = frozenset({errno.ETIMEDOUT, 10060})

# Transient mid-connect / stale-keepalive connection drops safe to retry once
# on idempotent GET requests:
# - 64 (ERROR_NETNAME_DELETED): "The specified network name is no longer available"
# - 10053 (WSAECONNABORTED): Software caused connection abort
# - 10054 (WSAECONNRESET): Connection reset by peer
_WIN_TRANSIENT_CONN_ERRORS = frozenset({64, 10053, 10054})
_POSIX_TRANSIENT_CONN_ERRNOS = frozenset(
    {errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE, 10053, 10054}
)

# Multi-IP hosts (e.g. OpenAlex, Crossref, PubMed) can fail through
# aiohappyeyeballs with a combined ``OSError("Multiple exceptions: ...")``
# that drops ``winerror`` and normalizes ``errno`` to EINVAL on Windows.
# Match the unambiguous OS error code tags CPython embeds in OSError.__str__.
_MULTI_TIMEOUT_TOKENS = tuple(
    dict.fromkeys(
        (
            "[WinError 121]",
            "[WinError 10060]",
            f"[Errno {errno.ETIMEDOUT}]",
            "[Errno 10060]",
        )
    )
)
_MULTI_TRANSIENT_CONN_TOKENS = tuple(
    dict.fromkeys(
        (
            "[WinError 64]",
            "[WinError 10053]",
            "[WinError 10054]",
            f"[Errno {errno.ECONNRESET}]",
            f"[Errno {errno.ECONNABORTED}]",
            "[Errno 10053]",
            "[Errno 10054]",
        )
    )
)

_NON_TRANSIENT_CONN_TYPES: tuple[type[BaseException], ...] = (
    ssl.SSLError,
    aiohttp.ClientConnectorCertificateError,
    aiohttp.ClientConnectorSSLError,
    aiohttp.ClientConnectorDNSError,
    ConnectionRefusedError,
    socket.gaierror,
)


def _walk_exception_chain(exc: BaseException) -> list[BaseException]:
    """Return ``exc`` and nested causes / ``os_error`` / exception-group items."""
    nodes: list[BaseException] = []
    stack: list[BaseException] = [exc]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        obj_id = id(cur)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        nodes.append(cur)
        for attr in ("os_error", "__cause__"):
            nested = getattr(cur, attr, None)
            if isinstance(nested, BaseException):
                stack.append(nested)
        if isinstance(cur, BaseExceptionGroup):
            for sub in cur.exceptions:
                if isinstance(sub, BaseException):
                    stack.append(sub)
    return nodes


def is_timeout_error(exc: BaseException) -> bool:
    """Return True if ``exc`` is or wraps an OS-level socket/connect timeout."""
    for cur in _walk_exception_chain(exc):
        if isinstance(cur, (asyncio.TimeoutError, TimeoutError)):
            return True
        if isinstance(cur, OSError):
            if getattr(cur, "winerror", None) in _WIN_TIMEOUT_ERRORS:
                return True
            if cur.errno in _POSIX_TIMEOUT_ERRNOS:
                return True
            msg = str(cur)
            if "Multiple exceptions:" in msg and any(
                tok in msg for tok in _MULTI_TIMEOUT_TOKENS
            ):
                return True
    return False


def is_transient_connection_error(exc: BaseException) -> bool:
    """Return True if ``exc`` is a transient connection drop/reset safe to retry.

    Covers stale keep-alive disconnects (``ServerDisconnectedError``), remote
    TCP resets (``ConnectionResetError`` / ``ECONNRESET``), and Windows IOCP
    ``ERROR_NETNAME_DELETED`` (WinError 64). Explicitly excludes timeouts
    (handled by the orchestrator's timeout/degradation path) as well as TLS,
    DNS, and ``ConnectionRefusedError`` failures.
    """
    if is_timeout_error(exc):
        return False
    chain = _walk_exception_chain(exc)
    if any(isinstance(cur, _NON_TRANSIENT_CONN_TYPES) for cur in chain):
        return False
    for cur in chain:
        if isinstance(
            cur,
            (
                aiohttp.ServerDisconnectedError,
                ConnectionResetError,
                ConnectionAbortedError,
                BrokenPipeError,
            ),
        ):
            return True
        if isinstance(cur, OSError):
            if getattr(cur, "winerror", None) in _WIN_TRANSIENT_CONN_ERRORS:
                return True
            if cur.errno in _POSIX_TRANSIENT_CONN_ERRNOS:
                return True
            msg = str(cur)
            if "Multiple exceptions:" in msg and any(
                tok in msg for tok in _MULTI_TRANSIENT_CONN_TOKENS
            ):
                return True
    return False


def remaining_outer_budget(
    call_started: float, deadline: float | None = None
) -> float | None:
    """Return remaining seconds against ``deadline`` or the active outer timeout."""
    if deadline is not None:
        return deadline - time.monotonic()
    outer = _active_outer_timeout.get()
    if outer is not None and outer > 0:
        return (call_started + float(outer)) - time.monotonic()
    return None


def transient_connection_retry_delay(
    host: str,
    exc: BaseException,
    *,
    retries_left: int,
    call_started: float,
    deadline: float | None = None,
    min_retry_budget: float = _DEFAULT_MIN_RETRY_HTTP_BUDGET_SECONDS,
) -> float | None:
    """Return retry delay (seconds) if ``exc`` warrants a single inline retry, else None."""
    if retries_left <= 0 or rate_limiter.is_degraded(host):
        return None
    if not is_transient_connection_error(exc):
        return None
    delay = max(0.0, _TRANSIENT_CONN_RETRY_DELAY_SECONDS)
    remaining = remaining_outer_budget(call_started, deadline)
    if remaining is not None and (remaining - delay) < min_retry_budget:
        return None
    return delay

# Per-HTTP-request timeout caps, kept strictly separate from the outer
# ``search_timeout`` that covers queueing, multi-variant walks, and retries.
_PER_REQUEST_CONNECT_TIMEOUT_SECONDS = 5.0
_PER_REQUEST_TOTAL_TIMEOUT_SECONDS = 10.0
_DEGRADED_REQUEST_TIMEOUT_SECONDS = 5.0

_active_outer_timeout: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "verifier_active_outer_timeout", default=None
)


def set_active_outer_timeout(
    seconds: float | None,
) -> contextvars.Token[float | None]:
    """Bind the orchestrator's current outer per-DB timeout for this task."""
    return _active_outer_timeout.set(seconds)


def reset_active_outer_timeout(token: contextvars.Token[float | None]) -> None:
    """Restore the previous outer per-DB timeout ContextVar value."""
    _active_outer_timeout.reset(token)


def build_request_timeout(
    host: str, *, remaining_outer: float | None = None
) -> aiohttp.ClientTimeout:
    """Build a per-HTTP-request ``ClientTimeout`` bounded below the outer budget.

    - Connect cap: 5 s (catches dead / black-holed sockets quickly).
    - Normal single-request cap: 10 s (or less when outer budget is tighter).
    - Degraded fast-fail cap: 5 s when ``host`` is experiencing consecutive
      timeouts (``rate_limiter.is_degraded(host)``).
    """
    cap = (
        _DEGRADED_REQUEST_TIMEOUT_SECONDS
        if rate_limiter.is_degraded(host)
        else _PER_REQUEST_TOTAL_TIMEOUT_SECONDS
    )
    outer = _active_outer_timeout.get()
    if outer is not None and outer > 0:
        cap = min(cap, float(outer))
    if remaining_outer is not None and remaining_outer > 0:
        cap = min(cap, float(remaining_outer))
    cap = max(1.0, cap)
    connect = min(_PER_REQUEST_CONNECT_TIMEOUT_SECONDS, cap)
    return aiohttp.ClientTimeout(total=cap, sock_connect=connect)


async def get_with_429_retry(
    session: aiohttp.ClientSession,
    url: str,
    *,
    host: str,
    park_key: str | None = None,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    rate: float | None = None,
    max_concurrent: int | None = None,
    max_429_retries: int = _DEFAULT_MAX_429_RETRIES,
    base_retry_delay: float | None = None,
    max_inline_retry_after: float = _DEFAULT_MAX_INLINE_RETRY_AFTER_SECONDS,
    default_park_seconds: float = _DEFAULT_429_PARK_SECONDS,
    park_floor_seconds: float = 0.0,
    deadline: float | None = None,
    min_retry_budget: float = _DEFAULT_MIN_RETRY_HTTP_BUDGET_SECONDS,
    before_first_attempt: Callable[[], None] | None = None,
    inspect_429: Callable[[aiohttp.ClientResponse], Awaitable[float | None]] | None = None,
    handle_response: Callable[[aiohttp.ClientResponse], Awaitable[T]],
) -> T:
    """Issue a paced HTTP GET with concurrency gating, post-acquire park checks,
    and inline backoff+retry for short transient HTTP 429 responses.

    - Re-checks park state both before and after ``acquire()`` so queued
      concurrent sources never fire into a freshly parked host.
    - ``park_key`` overrides the rate-limiter park/backoff key (defaults to
      ``host``) while keeping pacing and concurrency on ``host`` — e.g. so
      OpenAlex's free single-record DOI lookups stay unblocked while paid
      search endpoints are parked on an exhausted daily budget.
    - ``inspect_429`` can inspect a 429 response body/headers and return a
      positive park duration (seconds) to park immediately with zero retries
      (e.g. OpenAlex ``reason: "daily_budget"`` with ``X-RateLimit-Reset``).
    - Explicit long ``Retry-After`` (> ``max_inline_retry_after``) or
      ``max_429_retries == 0`` parks the host immediately without retrying
      (preserving e.g. OpenAlex's daily-budget park and anonymous S2's 300 s
      shared-pool park).
    - Short transient 429s (absent or small ``Retry-After``) push a soft
      ``rate_limiter.backoff()`` so concurrent siblings also wait out the
      brief window rather than hammering the same bucket.
    """
    effective_park_key = park_key or host
    effective_base_delay = (
        _DEFAULT_RETRY_429_BASE_DELAY_SECONDS
        if base_retry_delay is None
        else base_retry_delay
    )

    def _check_parked() -> None:
        if park_key is None:
            check_parked_url(url)
        else:
            remaining = rate_limiter.parked_remaining(effective_park_key)
            if remaining > 0:
                raise RateLimitedError(host, retry_after=remaining, status=429)

    _check_parked()
    call_started = time.monotonic()
    first_attempt_hook_ran = False
    conn_retries_left = _DEFAULT_MAX_CONN_RETRIES
    attempt = 0

    async with rate_limiter.concurrency_slot(host, max_concurrent=max_concurrent):
        while attempt <= max_429_retries:
            _check_parked()
            await rate_limiter.acquire(host, rate=rate)
            _check_parked()
            if not first_attempt_hook_ran and before_first_attempt is not None:
                before_first_attempt()
                first_attempt_hook_ran = True

            got_429 = False
            retry_after: float | None = None
            immediate_park: float | None = None
            req_timeout = build_request_timeout(
                host,
                remaining_outer=remaining_outer_budget(call_started, deadline),
            )
            try:
                async with session.get(
                    url, params=params, headers=headers, timeout=req_timeout
                ) as resp:
                    if resp.status == 429:
                        got_429 = True
                        retry_after = parse_retry_after(resp.headers.get("Retry-After"))
                        if inspect_429 is not None:
                            immediate_park = await inspect_429(resp)
                    else:
                        return await handle_response(resp)
            except Exception as exc:  # noqa: BLE001
                retry_delay = transient_connection_retry_delay(
                    host,
                    exc,
                    retries_left=conn_retries_left,
                    call_started=call_started,
                    deadline=deadline,
                    min_retry_budget=min_retry_budget,
                )
                if retry_delay is not None:
                    conn_retries_left -= 1
                    if retry_delay > 0:
                        await asyncio.sleep(retry_delay)
                    continue
                raise

            if not got_429:  # pragma: no cover - defensive
                raise RateLimitedError(host, default_park_seconds, status=429)

            if immediate_park is not None:
                park_seconds = max(
                    park_floor_seconds,
                    min(immediate_park, 900.0),
                )
                rate_limiter.park(effective_park_key, park_seconds)
                raise RateLimitedError(host, park_seconds, status=429)

            if (
                max_429_retries <= 0
                or (retry_after is not None and retry_after > max_inline_retry_after)
            ):
                park_seconds = max(
                    park_floor_seconds,
                    min(
                        retry_after if retry_after is not None else default_park_seconds,
                        900.0,
                    ),
                )
                rate_limiter.park(effective_park_key, park_seconds)
                raise RateLimitedError(host, park_seconds, status=429)

            delay = max(
                retry_after if retry_after is not None else 0.0,
                effective_base_delay * (attempt + 1),
            )
            has_budget = (
                deadline is None
                or (deadline - time.monotonic() - delay) >= min_retry_budget
            )

            if attempt < max_429_retries and has_budget:
                attempt += 1
                rate_limiter.backoff(host, delay)
                continue

            if attempt >= max_429_retries:
                park_seconds = max(
                    park_floor_seconds,
                    min(
                        retry_after if retry_after is not None else default_park_seconds,
                        900.0,
                    ),
                )
                rate_limiter.park(effective_park_key, park_seconds)
                raise RateLimitedError(host, park_seconds, status=429)

            rate_limiter.backoff(host, delay)
            raise RateLimitedError(host, delay, status=429)

    raise RateLimitedError(host, default_park_seconds, status=429)


_SESSION_BACKSTOP_TIMEOUT = aiohttp.ClientTimeout(total=300)


def get_session() -> aiohttp.ClientSession:
    """Return the process-wide verifier session, creating it on first use."""
    global _session
    if _session is None or _session.closed:
        connector = aiohttp.TCPConnector(ssl=create_ssl_context())
        # trust_env: honour HTTP(S)_PROXY / NO_PROXY and, on Windows, the
        # system proxy settings (urllib.request.getproxies reads the
        # registry). Without it the verifiers could not reach any database
        # from networks that only allow traffic through a proxy.
        #
        # The session-level timeout is only a backstop (the Settings maximum).
        # Each database call is bounded by the orchestrator's per-call
        # asyncio.wait_for, which reads the *current* search_timeout. The old
        # session timeout was frozen at the value when the session was
        # created, so raising the setting had no effect until a restart.
        _session = aiohttp.ClientSession(
            timeout=_SESSION_BACKSTOP_TIMEOUT, connector=connector, trust_env=True
        )
    return _session


async def close_session() -> None:
    """Close the shared session. Call from app shutdown."""
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


async def fetch_with_year_fallback(
    fetch_fn: Callable[[dict[str, str]], Awaitable[T | None]],
    params: dict[str, str],
    year_keys: Iterable[str],
) -> T | None:
    """Run a search with year-restricted params; if it produced nothing, retry
    once after stripping the year-related keys.

    Several verifiers (OpenAlex, OpenAIRE, Semantic Scholar) share this exact
    pattern: a ±1-year filter is applied for disambiguation, but a mis-parsed
    source year would silently exclude the correct paper. The single retry
    without the year keys recovers those cases without doubling traffic on
    the common path where the first call already returned hits.
    """
    best = await fetch_fn(params)
    drop = set(year_keys)
    if best is None and drop & params.keys():
        params_no_year = {k: v for k, v in params.items() if k not in drop}
        best = await fetch_fn(params_no_year)
    return best


def select_best_match(
    items: Iterable[Any],
    to_match: Callable[[dict[str, Any]], Any],
    *,
    limit: int = 5,
) -> Any:
    """Score up to ``limit`` dict items and return the highest-``raw_score`` match."""
    best = None
    for idx, item in enumerate(items):
        if idx >= limit:
            break
        if not isinstance(item, dict):
            continue
        match = to_match(item)
        if match and (best is None or match.raw_score > best.raw_score):
            best = match
    return best
