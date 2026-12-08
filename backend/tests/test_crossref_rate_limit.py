"""Regression tests for Crossref concurrency gating, transient 429 retries, and unparking."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

_BACKEND = Path(__file__).resolve().parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

os.environ.setdefault("ATFI_OUTPUT_DIR", tempfile.mkdtemp(prefix="atfi-test-"))
os.environ.setdefault("ATFI_NER_ENABLED", "false")

from models.source import ParsedSource  # noqa: E402
from scrapers.rate_limiter import RateLimiter  # noqa: E402
from services import settings_store  # noqa: E402
from verifiers import crossref  # noqa: E402
from verifiers._http import RateLimitedError  # noqa: E402


class _FakeResponse:
    def __init__(
        self,
        status: int,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._payload = payload or {}
        self.headers = headers or {}

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def json(self, content_type=None) -> dict[str, Any]:
        return self._payload


class _AsyncFakeGet:
    """Async context manager that runs an async handler inside ``async with session.get(...)``."""

    def __init__(self, handler, url: str, params, headers) -> None:
        self._handler = handler
        self._url = url
        self._params = params
        self._headers = headers
        self._resp: _FakeResponse | None = None

    async def __aenter__(self) -> _FakeResponse:
        self._resp = await self._handler(self._url, self._params, self._headers)
        return self._resp

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _AsyncFakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler

    def get(self, url: str, *, params=None, headers=None, timeout=None) -> _AsyncFakeGet:
        return _AsyncFakeGet(self._handler, url, params, headers)


def _matching_work(title: str, author_family: str = "Smith", year: int = 2021) -> dict[str, Any]:
    return {
        "title": [title],
        "author": [{"family": author_family, "given": "J."}],
        "published-print": {"date-parts": [[year]]},
        "container-title": ["Nature"],
        "DOI": f"10.1000/{author_family.lower()}-{year}",
    }


def _make_source(idx: int) -> ParsedSource:
    title = f"Deep Learning Study {idx}"
    return ParsedSource(
        raw_text=f"Smith, J. (2021). {title}. Nature.",
        title=title,
        authors=["Smith, J."],
        year=2021,
        journal="Nature",
        parse_confidence=0.9,
    )


# --- RateLimiter concurrency_slot & backoff ----------------------------------


def test_rate_limiter_concurrency_slot_serializes_crossref_and_releases_on_cancel() -> None:
    async def scenario() -> tuple[int, int]:
        rl = RateLimiter()
        assert rl.concurrency_limit_for("api.crossref.org") == 1
        assert rl.concurrency_limit_for("api.openalex.org") is None

        # Crossref must never allow >1 simultaneous in-flight holder.
        in_flight = 0
        max_crossref = 0

        async def hold_crossref() -> None:
            nonlocal in_flight, max_crossref
            async with rl.concurrency_slot("api.crossref.org"):
                in_flight += 1
                max_crossref = max(max_crossref, in_flight)
                await asyncio.sleep(0.04)
                in_flight -= 1

        await asyncio.gather(*(hold_crossref() for _ in range(3)))

        # A cancelled queued waiter must not leak semaphore capacity.
        entered = asyncio.Event()
        release = asyncio.Event()

        async def first_holder() -> None:
            async with rl.concurrency_slot("api.crossref.org"):
                entered.set()
                await release.wait()

        holder_task = asyncio.create_task(first_holder())
        await entered.wait()

        async def cancelled_waiter() -> None:
            async with rl.concurrency_slot("api.crossref.org"):
                pass

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(cancelled_waiter(), timeout=0.01)

        release.set()
        await holder_task

        # Capacity must still be intact immediately afterwards.
        async with rl.concurrency_slot("api.crossref.org"):
            pass

        # Uncapped domains remain fully concurrent.
        oa_in_flight = 0
        max_oa = 0
        barrier = asyncio.Event()

        async def hold_openalex() -> None:
            nonlocal oa_in_flight, max_oa
            async with rl.concurrency_slot("api.openalex.org"):
                oa_in_flight += 1
                max_oa = max(max_oa, oa_in_flight)
                if oa_in_flight == 3:
                    barrier.set()
                await asyncio.wait_for(barrier.wait(), timeout=0.5)
                oa_in_flight -= 1

        await asyncio.gather(*(hold_openalex() for _ in range(3)))
        return max_crossref, max_oa

    max_crossref, max_oa = asyncio.run(scenario())
    assert max_crossref == 1
    assert max_oa == 3


def test_rate_limiter_backoff_delays_acquire_without_parking() -> None:
    async def scenario() -> tuple[float, float, float]:
        rl = RateLimiter()
        rl.backoff("api.crossref.org", 0.12)
        parked = rl.parked_remaining("api.crossref.org")

        start = time.monotonic()
        await rl.acquire("api.crossref.org", rate=0.0)
        waited = time.monotonic() - start

        # unpark clears both park and backoff windows.
        rl.park("api.crossref.org", 30.0)
        rl.backoff("api.crossref.org", 30.0)
        rl.unpark("api.crossref.org")
        t_after = time.monotonic()
        await rl.acquire("api.crossref.org", rate=0.0)
        after_unpark = time.monotonic() - t_after
        return parked, waited, after_unpark

    parked, waited, after_unpark = asyncio.run(scenario())
    assert parked == 0.0
    assert waited >= 0.10
    assert after_unpark < 0.05


# --- Crossref concurrency, mailto, and 429 handling --------------------------


@pytest.mark.parametrize("polite_email", ["", "researcher@university.edu"])
def test_crossref_three_concurrent_sources_never_overlap_in_flight(
    monkeypatch, polite_email: str
) -> None:
    limiter = RateLimiter()
    limiter._rates["api.crossref.org"] = 0.01
    monkeypatch.setattr(crossref, "rate_limiter", limiter)
    monkeypatch.setattr("verifiers._http.rate_limiter", limiter)
    monkeypatch.setattr(crossref, "_POLITE_POOL_PACE_SECONDS", 0.01)

    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(update={"polite_pool_email": polite_email}),
    )

    in_flight = 0
    max_in_flight = 0
    seen_params: list[dict[str, str]] = []

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            seen_params.append(dict(params or {}))
            if in_flight > 1:
                return _FakeResponse(429)
            await asyncio.sleep(0.05)
            title = (params or {}).get("query.title", "")
            return _FakeResponse(200, {"message": {"items": [_matching_work(title)]}})
        finally:
            in_flight -= 1

    monkeypatch.setattr(crossref, "get_session", lambda: _AsyncFakeSession(handler))

    async def scenario():
        return await asyncio.gather(
            *(crossref.search(_make_source(i), timeout=10.0) for i in range(3))
        )

    results = asyncio.run(scenario())
    assert max_in_flight == 1
    assert all(r is not None and r.score >= 0.9 for r in results)
    if polite_email:
        assert all(p.get("mailto") == polite_email for p in seen_params)
    else:
        assert all("mailto" not in p for p in seen_params)


def test_crossref_transient_429_retries_inline_without_parking(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["api.crossref.org"] = 0.0
    monkeypatch.setattr(crossref, "rate_limiter", limiter)
    monkeypatch.setattr("verifiers._http.rate_limiter", limiter)
    monkeypatch.setattr(crossref, "_RETRY_429_BASE_DELAY_SECONDS", 0.02)

    attempts = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return _FakeResponse(429)
        title = (params or {}).get("query.title", "")
        return _FakeResponse(200, {"message": {"items": [_matching_work(title)]}})

    monkeypatch.setattr(crossref, "get_session", lambda: _AsyncFakeSession(handler))

    result = asyncio.run(crossref.search(_make_source(1), timeout=10.0))
    assert attempts == 2
    assert result is not None and result.score >= 0.9
    assert limiter.parked_remaining("api.crossref.org") == 0.0


def test_crossref_sustained_429_parks_host_and_siblings_fail_fast(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["api.crossref.org"] = 0.0
    monkeypatch.setattr(crossref, "rate_limiter", limiter)
    monkeypatch.setattr("verifiers._http.rate_limiter", limiter)
    monkeypatch.setattr(crossref, "_RETRY_429_BASE_DELAY_SECONDS", 0.02)
    monkeypatch.setattr(crossref, "_DEFAULT_CROSSREF_PARK_SECONDS", 10.0)

    http_calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal http_calls
        http_calls += 1
        await asyncio.sleep(0.01)
        return _FakeResponse(429)

    monkeypatch.setattr(crossref, "get_session", lambda: _AsyncFakeSession(handler))

    async def scenario():
        return await asyncio.gather(
            crossref.search(_make_source(1), timeout=10.0),
            crossref.search(_make_source(2), timeout=10.0),
            return_exceptions=True,
        )

    outcomes = asyncio.run(scenario())
    assert all(isinstance(o, RateLimitedError) for o in outcomes)
    # First source spent 1 + _MAX_429_RETRIES = 3 attempts and parked the host;
    # the queued sibling woke up, re-checked the park, and failed fast with 0 HTTP calls.
    assert http_calls == crossref._MAX_429_RETRIES + 1
    assert limiter.parked_remaining("api.crossref.org") > 5.0


def test_crossref_long_retry_after_parks_immediately_without_retrying(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["api.crossref.org"] = 0.0
    monkeypatch.setattr(crossref, "rate_limiter", limiter)
    monkeypatch.setattr("verifiers._http.rate_limiter", limiter)

    http_calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal http_calls
        http_calls += 1
        return _FakeResponse(429, headers={"Retry-After": "30"})

    monkeypatch.setattr(crossref, "get_session", lambda: _AsyncFakeSession(handler))

    with pytest.raises(RateLimitedError) as exc_info:
        asyncio.run(crossref.search(_make_source(1), timeout=10.0))

    assert http_calls == 1
    assert exc_info.value.retry_after == 30.0
    assert limiter.parked_remaining("api.crossref.org") > 25.0


def test_crossref_short_deadline_429_defers_softly_without_poisoning_sibling(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["api.crossref.org"] = 0.0
    monkeypatch.setattr(crossref, "rate_limiter", limiter)
    monkeypatch.setattr("verifiers._http.rate_limiter", limiter)
    monkeypatch.setattr(crossref, "_RETRY_429_BASE_DELAY_SECONDS", 0.08)
    monkeypatch.setattr(crossref, "_MIN_RETRY_HTTP_BUDGET_SECONDS", 1.5)

    calls = 0
    first_entered = asyncio.Event()

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_entered.set()
            await asyncio.sleep(0.03)
            return _FakeResponse(429)
        title = (params or {}).get("query.title", "")
        return _FakeResponse(200, {"message": {"items": [_matching_work(title)]}})

    monkeypatch.setattr(crossref, "get_session", lambda: _AsyncFakeSession(handler))

    async def scenario():
        # Source 1 has timeout=1.6 -> effective deadline = 0.85 s, less than
        # delay (0.08 s) + _MIN_RETRY_HTTP_BUDGET_SECONDS (1.5 s), so it cannot
        # retry inline and must back off softly instead of parking globally.
        t1 = asyncio.create_task(crossref.search(_make_source(1), timeout=1.6))
        await first_entered.wait()
        t2 = asyncio.create_task(crossref.search(_make_source(2), timeout=10.0))
        return await asyncio.gather(t1, t2, return_exceptions=True)

    res1, res2 = asyncio.run(scenario())
    assert isinstance(res1, RateLimitedError)
    assert limiter.parked_remaining("api.crossref.org") == 0.0
    assert not isinstance(res2, Exception)
    assert res2 is not None and res2.score >= 0.9
    assert calls == 2


def test_crossref_three_concurrent_doi_lookups_never_overlap(monkeypatch) -> None:
    limiter = RateLimiter()
    monkeypatch.setattr(crossref, "rate_limiter", limiter)
    monkeypatch.setattr("verifiers._http.rate_limiter", limiter)
    monkeypatch.setattr(crossref, "_DOI_POLITE_PACE_SECONDS", 0.01)

    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(update={"polite_pool_email": "scholar@uni.edu"}),
    )

    in_flight = 0
    max_in_flight = 0
    seen_urls: list[str] = []
    seen_params: list[dict[str, str]] = []

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            seen_urls.append(url)
            seen_params.append(dict(params or {}))
            if in_flight > 1:
                return _FakeResponse(429)
            await asyncio.sleep(0.03)
            requested_doi = url.rsplit("/", 1)[-1].replace("%2F", "/")
            work = {**_matching_work("DOI Paper"), "DOI": requested_doi}
            return _FakeResponse(200, {"message": work})
        finally:
            in_flight -= 1

    monkeypatch.setattr(crossref, "get_session", lambda: _AsyncFakeSession(handler))

    sources = [
        ParsedSource(
            raw_text=f"Smith, J. (2021). DOI Paper. https://doi.org/10.1000/doi-{i}",
            title="DOI Paper",
            authors=["Smith, J."],
            year=2021,
            url=f"https://doi.org/10.1000/doi-{i}",
        )
        for i in range(3)
    ]

    async def scenario():
        return await asyncio.gather(*(crossref.search(s, timeout=10.0) for s in sources))

    results = asyncio.run(scenario())
    assert max_in_flight == 1
    assert len(seen_urls) == 3
    assert all("/works/10.1000%2Fdoi-" in u for u in seen_urls)
    assert all(r is not None and r.score >= 0.9 for r in results)
    assert all(p.get("mailto") == "scholar@uni.edu" for p in seen_params)


def test_updating_polite_pool_email_unparks_crossref(monkeypatch, tmp_path: Path) -> None:
    from api import settings as api_settings
    from config import settings as app_config

    monkeypatch.setattr(type(app_config), "get_settings_path", lambda self: tmp_path / "settings.json")
    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(update={"polite_pool_email": ""}),
    )

    api_settings.rate_limiter.park("api.crossref.org", 60.0)
    try:
        assert api_settings.rate_limiter.parked_remaining("api.crossref.org") > 0.0
        asyncio.run(api_settings.update_settings({"polite_pool_email": "scholar@uni.edu"}))
        assert api_settings.rate_limiter.parked_remaining("api.crossref.org") == 0.0
    finally:
        api_settings.rate_limiter.unpark("api.crossref.org")
