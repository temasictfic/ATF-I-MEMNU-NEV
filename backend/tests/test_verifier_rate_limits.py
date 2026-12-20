"""Regression tests for concurrency gating, post-acquire park checks, 429 retries, and unparking across verifiers."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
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
from services.daily_quota import DailyQuota  # noqa: E402
from verifiers import (  # noqa: E402
    _http,
    arxiv,
    base as base_verifier,
    open_library,
    openaire,
    openalex,
    pubmed,
    semantic_scholar,
    wos,
)
from verifiers._http import RateLimitedError  # noqa: E402


class _FakeResponse:
    def __init__(
        self,
        status: int,
        payload: dict[str, Any] | None = None,
        *,
        text_body: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._payload = payload or {}
        self._text = text_body
        self.headers = headers or {}

    async def json(self, content_type=None) -> dict[str, Any]:
        return self._payload

    async def text(self) -> str:
        return self._text


class _AsyncFakeGet:
    def __init__(self, handler, url: str, params, headers) -> None:
        self._handler = handler
        self._url = url
        self._params = params
        self._headers = headers

    async def __aenter__(self) -> _FakeResponse:
        return await self._handler(self._url, self._params, self._headers)

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _AsyncFakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler

    def get(self, url: str, *, params=None, headers=None, timeout=None) -> _AsyncFakeGet:
        return _AsyncFakeGet(self._handler, url, params, headers)


def _source(title: str = "Deep Learning Paper", *, url: str | None = None) -> ParsedSource:
    return ParsedSource(
        raw_text=f"Smith, J. (2021). {title}. Nature.",
        title=title,
        authors=["Smith, J."],
        year=2021,
        journal="Nature",
        url=url,
        parse_confidence=0.9,
    )


def test_rate_limiter_concurrency_limits_configured_for_strict_hosts() -> None:
    rl = RateLimiter()
    assert rl.concurrency_limit_for("api.crossref.org") == 1
    assert rl.concurrency_limit_for("export.arxiv.org") == 1
    assert rl.concurrency_limit_for("api.semanticscholar.org") == 1
    assert rl.concurrency_limit_for("api.base-search.net") == 1
    assert rl.concurrency_limit_for("openlibrary.org") == 1
    assert rl.rate_for("eutils.ncbi.nlm.nih.gov") == 0.45


def test_acquire_or_rate_limited_rechecks_park_after_acquire(monkeypatch) -> None:
    limiter = RateLimiter()
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    async def scenario() -> None:
        await limiter.acquire("www.ebi.ac.uk", rate=0.08)

        async def park_soon() -> None:
            await asyncio.sleep(0.02)
            limiter.park("www.ebi.ac.uk", 30.0)

        parker = asyncio.create_task(park_soon())
        with pytest.raises(RateLimitedError):
            await _http.acquire_or_rate_limited("www.ebi.ac.uk", 2.0, rate=0.08)
        await parker

    asyncio.run(scenario())


def test_pubmed_retries_short_retry_after_429_and_succeeds(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["eutils.ncbi.nlm.nih.gov"] = 0.0
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "_DEFAULT_RETRY_429_BASE_DELAY_SECONDS", 0.02)

    esearch_calls = 0
    esummary_calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal esearch_calls, esummary_calls
        if "esearch" in url:
            esearch_calls += 1
            if esearch_calls == 1:
                return _FakeResponse(429, headers={"Retry-After": "0.02"})
            return _FakeResponse(200, {"esearchresult": {"idlist": ["12345"]}})
        esummary_calls += 1
        return _FakeResponse(
            200,
            {
                "result": {
                    "12345": {
                        "title": "Deep Learning Paper",
                        "authors": [{"name": "Smith J"}],
                        "pubdate": "2021 Jan",
                        "fulljournalname": "Nature",
                        "articleids": [{"idtype": "doi", "value": "10.1000/pm1"}],
                    }
                }
            },
        )

    monkeypatch.setattr(pubmed, "get_session", lambda: _AsyncFakeSession(handler))

    res = asyncio.run(pubmed.search(_source()))
    assert esearch_calls == 2
    assert esummary_calls == 1
    assert res is not None and res.score >= 0.9
    assert limiter.parked_remaining("eutils.ncbi.nlm.nih.gov") == 0.0


def test_pubmed_anonymous_caps_in_flight_to_2(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["eutils.ncbi.nlm.nih.gov"] = 0.0
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    in_flight = 0
    max_in_flight = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.03)
            if "esearch" in url:
                return _FakeResponse(200, {"esearchresult": {"idlist": ["12345"]}})
            return _FakeResponse(
                200,
                {
                    "result": {
                        "12345": {
                            "title": "Deep Learning Paper",
                            "authors": [{"name": "Smith J"}],
                            "pubdate": "2021",
                            "fulljournalname": "Nature",
                            "articleids": [],
                        }
                    }
                },
            )
        finally:
            in_flight -= 1

    monkeypatch.setattr(pubmed, "get_session", lambda: _AsyncFakeSession(handler))

    async def scenario():
        return await asyncio.gather(*(pubmed.search(_source()) for _ in range(3)))

    results = asyncio.run(scenario())
    assert max_in_flight <= 2
    assert all(r is not None and r.score >= 0.8 for r in results)


def test_arxiv_four_sources_serialize_single_connection_without_fake_rate_limit(monkeypatch) -> None:
    assert arxiv._PACING_MAX_WAIT_SECONDS >= 15.0

    limiter = RateLimiter()
    limiter._rates["export.arxiv.org"] = 0.04
    monkeypatch.setattr(arxiv, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    in_flight = 0
    max_in_flight = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.05)  # slower than pace: must still not overlap!
            aid = (params or {}).get("id_list", "2101.00001")
            xml = f"""<?xml version="1.0" encoding="UTF-8"?>
            <feed xmlns="http://www.w3.org/2005/Atom">
              <entry>
                <id>http://arxiv.org/abs/{aid}v1</id>
                <title>Deep Learning Paper</title>
                <published>2021-01-01T00:00:00Z</published>
                <author><name>Smith, J.</name></author>
                <link type="text/html" href="https://arxiv.org/abs/{aid}v1"/>
              </entry>
            </feed>"""
            return _FakeResponse(200, text_body=xml)
        finally:
            in_flight -= 1

    monkeypatch.setattr(arxiv, "get_session", lambda: _AsyncFakeSession(handler))

    sources = [
        _source(url=f"https://arxiv.org/abs/2101.0000{i}")
        for i in range(1, 5)
    ]

    async def scenario():
        sem = asyncio.Semaphore(3)

        async def run_one(s: ParsedSource):
            async with sem:
                return await arxiv.search(s)

        return await asyncio.gather(*(run_one(s) for s in sources))

    results = asyncio.run(scenario())
    assert max_in_flight == 1
    assert all(r is not None and r.score >= 0.9 for r in results)


def test_semantic_scholar_anonymous_429_parks_300s_and_siblings_do_not_fire(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["api.semanticscholar.org"] = 0.0
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    http_calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal http_calls
        http_calls += 1
        await asyncio.sleep(0.02)
        return _FakeResponse(429)

    monkeypatch.setattr(semantic_scholar, "get_session", lambda: _AsyncFakeSession(handler))

    async def scenario():
        return await asyncio.gather(
            *(semantic_scholar.search(_source(f"Paper {i}")) for i in range(3)),
            return_exceptions=True,
        )

    outcomes = asyncio.run(scenario())
    assert all(isinstance(o, RateLimitedError) for o in outcomes)
    assert http_calls == 1
    assert limiter.parked_remaining("api.semanticscholar.org") > 250.0


def test_semantic_scholar_keyed_serializes_and_retries_transient_429(monkeypatch) -> None:
    limiter = RateLimiter()
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    monkeypatch.setattr(semantic_scholar, "_KEYED_PACE_SECONDS", 0.01)
    monkeypatch.setattr(_http, "_DEFAULT_RETRY_429_BASE_DELAY_SECONDS", 0.02)

    in_flight = 0
    max_in_flight = 0
    calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal in_flight, max_in_flight, calls
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        calls += 1
        try:
            await asyncio.sleep(0.02)
            if calls == 1:
                return _FakeResponse(429)
            title = (params or {}).get("query", "")
            return _FakeResponse(
                200,
                {
                    "data": [
                        {
                            "title": title,
                            "authors": [{"name": "Smith, J."}],
                            "year": 2021,
                            "venue": "Nature",
                            "externalIds": {"DOI": "10.1000/s2"},
                        }
                    ]
                },
            )
        finally:
            in_flight -= 1

    monkeypatch.setattr(semantic_scholar, "get_session", lambda: _AsyncFakeSession(handler))

    async def scenario():
        return await asyncio.gather(
            *(semantic_scholar.search(_source(f"Paper {i}"), api_key="s2-key") for i in range(3))
        )

    results = asyncio.run(scenario())
    assert max_in_flight == 1
    assert calls == 4  # 1 transient 429 + 3 successful requests
    assert all(r is not None and r.score >= 0.9 for r in results)
    assert limiter.parked_remaining("api.semanticscholar.org") == 0.0


def test_openalex_daily_budget_429_parks_immediately_while_short_burst_retries(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["api.openalex.org"] = 0.0
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "_DEFAULT_RETRY_429_BASE_DELAY_SECONDS", 0.02)

    # 1. Short burst 429 (Retry-After <= 4 s) retries inline and succeeds.
    burst_calls = 0

    async def burst_handler(url: str, params, headers) -> _FakeResponse:
        nonlocal burst_calls
        burst_calls += 1
        if burst_calls == 1:
            return _FakeResponse(429, headers={"Retry-After": "0.02"})
        return _FakeResponse(
            200,
            {
                "results": [
                    {
                        "display_name": "Deep Learning Paper",
                        "authorships": [{"author": {"display_name": "Smith, J."}}],
                        "publication_year": 2021,
                        "doi": "https://doi.org/10.1000/oa1",
                        "primary_location": {"source": {"display_name": "Nature"}},
                    }
                ]
            },
        )

    monkeypatch.setattr(openalex, "get_session", lambda: _AsyncFakeSession(burst_handler))
    res = asyncio.run(openalex.search(_source(), api_key="oa-key"))
    assert burst_calls == 2
    assert res is not None and res.score >= 0.9
    assert limiter.parked_remaining("api.openalex.org") == 0.0

    # 2. Daily budget 429 (Retry-After: 27612) parks immediately with 0 retries.
    budget_calls = 0

    async def budget_handler(url: str, params, headers) -> _FakeResponse:
        nonlocal budget_calls
        budget_calls += 1
        return _FakeResponse(429, headers={"Retry-After": "27612"})

    monkeypatch.setattr(openalex, "get_session", lambda: _AsyncFakeSession(budget_handler))
    with pytest.raises(RateLimitedError) as exc_info:
        asyncio.run(openalex.search(_source()))
    assert budget_calls == 1
    assert exc_info.value.retry_after == 900.0
    assert limiter.parked_remaining("api.openalex.org") > 850.0


def test_openalex_daily_budget_json_and_x_ratelimit_reset_parks_immediately_without_retry(
    monkeypatch,
) -> None:
    limiter = RateLimiter()
    limiter._rates["api.openalex.org"] = 0.0
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "_DEFAULT_RETRY_429_BASE_DELAY_SECONDS", 0.02)

    calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal calls
        calls += 1
        # No Retry-After header — only OpenAlex's JSON reason + X-RateLimit-Reset.
        return _FakeResponse(
            429,
            payload={
                "error": "Rate limit exceeded",
                "reason": "daily_budget",
                "message": "Today's daily credit budget has been exhausted.",
            },
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "39600",
            },
        )

    monkeypatch.setattr(openalex, "get_session", lambda: _AsyncFakeSession(handler))
    with pytest.raises(RateLimitedError) as exc_info:
        asyncio.run(openalex.search(_source(), api_key="oa-key"))
    assert calls == 1
    assert exc_info.value.retry_after == 900.0
    assert limiter.parked_remaining("api.openalex.org") > 850.0


def test_openalex_free_single_record_doi_lookup_succeeds_even_when_search_budget_parked(
    monkeypatch,
) -> None:
    limiter = RateLimiter()
    limiter._rates["api.openalex.org"] = 0.0
    # Simulate an exhausted daily search budget parking api.openalex.org.
    limiter.park("api.openalex.org", 900.0)
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    seen_urls: list[str] = []
    seen_params: list[Any] = []

    async def handler(url: str, params, headers) -> _FakeResponse:
        seen_urls.append(url)
        seen_params.append(params)
        return _FakeResponse(
            200,
            {
                "id": "https://openalex.org/W2741809807",
                "display_name": "Deep Learning Paper",
                "authorships": [{"author": {"display_name": "Smith, J."}}],
                "publication_year": 2021,
                "doi": "https://doi.org/10.1000/oa-doi",
                "primary_location": {"source": {"display_name": "Nature"}},
            },
        )

    monkeypatch.setattr(openalex, "get_session", lambda: _AsyncFakeSession(handler))

    doi_source = ParsedSource(
        raw_text="Smith, J. (2021). Deep Learning Paper. Nature. https://doi.org/10.1000/oa-doi",
        title="Deep Learning Paper",
        authors=["Smith, J."],
        year=2021,
        journal="Nature",
        url="https://doi.org/10.1000/oa-doi",
        parse_confidence=0.9,
    )
    res = asyncio.run(openalex.search(doi_source, api_key="oa-key"))
    assert res is not None and res.score >= 0.9
    assert seen_urls == ["https://api.openalex.org/works/https://doi.org/10.1000/oa-doi"]
    assert seen_params == [{"api_key": "oa-key", "select": openalex._OPENALEX_SELECT}]

    # A title-only source (no DOI) still fails fast with 0 HTTP calls while parked.
    with pytest.raises(RateLimitedError):
        asyncio.run(openalex.search(_source(), api_key="oa-key"))
    assert len(seen_urls) == 1


def test_openalex_title_search_makes_single_call_without_year_fallback_on_miss(
    monkeypatch,
) -> None:
    limiter = RateLimiter()
    limiter._rates["api.openalex.org"] = 0.0
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    seen_params: list[dict[str, str]] = []

    async def handler(url: str, params, headers) -> _FakeResponse:
        seen_params.append(dict(params or {}))
        return _FakeResponse(200, {"results": []})

    monkeypatch.setattr(openalex, "get_session", lambda: _AsyncFakeSession(handler))
    res = asyncio.run(openalex.search(_source(), api_key="oa-key"))
    assert res is None
    assert len(seen_params) == 1
    assert seen_params[0]["per_page"] == "10"
    assert seen_params[0]["select"] == openalex._OPENALEX_SELECT
    assert "filter" not in seen_params[0]


def test_openalex_malformed_doi_400_falls_back_to_title_search(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["api.openalex.org"] = 0.0
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    seen_urls: list[str] = []

    async def handler(url: str, params, headers) -> _FakeResponse:
        seen_urls.append(url)
        if "/works/https://doi.org/" in url:
            return _FakeResponse(400, {"error": "Invalid DOI"})
        return _FakeResponse(
            200,
            {
                "results": [
                    {
                        "display_name": "Deep Learning Paper",
                        "authorships": [{"author": {"display_name": "Smith, J."}}],
                        "publication_year": 2021,
                        "doi": "https://doi.org/10.1000/oa-fallback",
                        "primary_location": {"source": {"display_name": "Nature"}},
                    }
                ]
            },
        )

    monkeypatch.setattr(openalex, "get_session", lambda: _AsyncFakeSession(handler))

    source = ParsedSource(
        raw_text="Smith, J. (2021). Deep Learning Paper. Nature. https://doi.org/10.1000/bad%doi",
        title="Deep Learning Paper",
        authors=["Smith, J."],
        year=2021,
        journal="Nature",
        url="https://doi.org/10.1000/bad%doi",
        parse_confidence=0.9,
    )
    res = asyncio.run(openalex.search(source, api_key="oa-key"))
    assert res is not None and res.score >= 0.9
    assert len(seen_urls) == 2
    assert "/works/https://doi.org/" in seen_urls[0]
    assert seen_urls[1] == openalex.OPENALEX_API


def test_openaire_post_acquire_park_skips_window_and_http(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["api.openaire.eu"] = 0.08
    limiter.register_window("api.openaire.eu", 2, 3600)
    monkeypatch.setattr(openaire, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    async def no_token() -> None:
        return None

    monkeypatch.setattr(openaire, "get_access_token", no_token)

    http_calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal http_calls
        http_calls += 1
        return _FakeResponse(200, {"results": []})

    monkeypatch.setattr(openaire, "get_session", lambda: _AsyncFakeSession(handler))

    async def scenario() -> None:
        await limiter.acquire("api.openaire.eu", rate=0.08)

        async def park_soon() -> None:
            await asyncio.sleep(0.02)
            limiter.park("api.openaire.eu", 60.0)

        parker = asyncio.create_task(park_soon())
        with pytest.raises(RateLimitedError):
            await openaire.search(_source())
        await parker

    asyncio.run(scenario())
    assert http_calls == 0
    # Sliding window must not have been consumed by the parked waiter.
    assert limiter.consume_window("api.openaire.eu") is True
    assert limiter.consume_window("api.openaire.eu") is True


def test_base_and_wos_free_serialize_and_retry_transient_429(monkeypatch, tmp_path: Path) -> None:
    limiter = RateLimiter()
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "_DEFAULT_RETRY_429_BASE_DELAY_SECONDS", 0.02)
    monkeypatch.setattr(base_verifier, "_BASE_PACE_SECONDS", 0.01)

    # BASE: 3 concurrent sources serialized to max_in_flight=1 + transient 429 retried
    base_in_flight = 0
    base_max = 0
    base_calls = 0

    async def base_handler(url: str, params, headers) -> _FakeResponse:
        nonlocal base_in_flight, base_max, base_calls
        base_in_flight += 1
        base_max = max(base_max, base_in_flight)
        base_calls += 1
        try:
            await asyncio.sleep(0.02)
            if base_calls == 1:
                return _FakeResponse(429)
            return _FakeResponse(
                200,
                {
                    "response": {
                        "docs": [
                            {
                                "dctitle": "Deep Learning Paper",
                                "dccreator": ["Smith, J."],
                                "dcyear": "2021",
                                "dcsource": "Nature",
                                "dcdoi": "10.1000/base1",
                            }
                        ]
                    }
                },
            )
        finally:
            base_in_flight -= 1

    monkeypatch.setattr(base_verifier, "get_session", lambda: _AsyncFakeSession(base_handler))

    async def run_base():
        return await asyncio.gather(
            *(base_verifier.search(_source(), api_key="base-k") for _ in range(3))
        )

    base_results = asyncio.run(run_base())
    assert base_max == 1
    assert base_calls == 4
    assert all(r is not None and r.score >= 0.9 for r in base_results)

    # WoS Starter Free: serialized to max_in_flight=1 + transient 429 does NOT double-spend daily quota
    quota = DailyQuota(tmp_path / "quota.json")
    monkeypatch.setattr(wos, "daily_quota", quota)
    monkeypatch.setattr(wos, "rate_limiter", limiter)
    monkeypatch.setattr(wos, "_wos_pace_seconds", lambda tier=None: 0.01)
    settings_base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        settings_base.model_copy(
            update={"api_keys": {"wos": "wos-k", "wos_tier": "starter_free"}}
        ),
    )

    wos_in_flight = 0
    wos_max = 0
    wos_calls = 0

    async def wos_handler(url: str, params, headers) -> _FakeResponse:
        nonlocal wos_in_flight, wos_max, wos_calls
        wos_in_flight += 1
        wos_max = max(wos_max, wos_in_flight)
        wos_calls += 1
        try:
            await asyncio.sleep(0.02)
            if wos_calls == 1:
                return _FakeResponse(429)
            return _FakeResponse(
                200,
                {
                    "hits": [
                        {
                            "title": "Deep Learning Paper",
                            "names": {"authors": [{"displayName": "Smith, J."}]},
                            "source": {"sourceTitle": "Nature", "publishYear": 2021},
                            "identifiers": {"doi": "10.1000/wos1"},
                        }
                    ]
                },
            )
        finally:
            wos_in_flight -= 1

    monkeypatch.setattr(wos, "get_session", lambda: _AsyncFakeSession(wos_handler))

    async def run_wos():
        return await asyncio.gather(*(wos.search(_source(), api_key="wos-k") for _ in range(3)))

    wos_results = asyncio.run(run_wos())
    assert wos_max == 1
    assert wos_calls == 4  # 1 transient 429 + 3 successful requests
    assert quota.used("wos:starter_free") == 3  # 1 logical query per source, not 4!
    assert all(r is not None and r.score >= 0.9 for r in wos_results)


def test_updating_api_keys_and_polite_email_unparks_hosts(monkeypatch, tmp_path: Path) -> None:
    from api import settings as api_settings
    from config import settings as app_config

    monkeypatch.setattr(type(app_config), "get_settings_path", lambda self: tmp_path / "settings.json")
    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(update={"api_keys": {}, "polite_pool_email": ""}),
    )

    hosts = (
        "api.openalex.org",
        "api.openalex.org:single",
        "eutils.ncbi.nlm.nih.gov",
        "api.base-search.net",
        "api.crossref.org",
    )
    try:
        for h in ("api.openalex.org", "api.openalex.org:single", "eutils.ncbi.nlm.nih.gov", "api.base-search.net"):
            api_settings.rate_limiter.park(h, 60.0)
        asyncio.run(
            api_settings.update_settings(
                {"api_keys": {"openalex": "oa-k", "pubmed": "pm-k", "base": "bs-k"}}
            )
        )
        for h in ("api.openalex.org", "api.openalex.org:single", "eutils.ncbi.nlm.nih.gov", "api.base-search.net"):
            assert api_settings.rate_limiter.parked_remaining(h) == 0.0

        for h in ("api.crossref.org", "api.openalex.org", "api.openalex.org:single", "eutils.ncbi.nlm.nih.gov"):
            api_settings.rate_limiter.park(h, 60.0)
        asyncio.run(api_settings.update_settings({"polite_pool_email": "user@uni.edu"}))
        for h in ("api.crossref.org", "api.openalex.org", "api.openalex.org:single", "eutils.ncbi.nlm.nih.gov"):
            assert api_settings.rate_limiter.parked_remaining(h) == 0.0
    finally:
        for h in hosts:
            api_settings.rate_limiter.unpark(h)


def test_rate_limiter_timeout_degradation_and_self_healing(monkeypatch) -> None:
    rl = RateLimiter()
    host = "www.ebi.ac.uk"
    assert not rl.is_degraded(host)

    # First timeout alone does not trigger fast-fail mode.
    assert rl.record_timeout(host) is False
    assert not rl.is_degraded(host)

    # Second consecutive timeout enters fast-fail degraded mode.
    assert rl.record_timeout(host) is True
    assert rl.is_degraded(host)

    # Any successful response heals immediately.
    rl.record_success(host)
    assert not rl.is_degraded(host)

    # TTL expiration also clears degraded mode cleanly.
    monkeypatch.setattr(rl, "_DEGRADED_TTL_SECONDS", 0.01)
    rl.record_timeout(host)
    rl.record_timeout(host)
    assert rl.is_degraded(host)
    rl._degraded_until[host] -= 1.0
    assert not rl.is_degraded(host)


def test_build_request_timeout_caps_normal_outer_and_degraded(monkeypatch) -> None:
    limiter = RateLimiter()
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    host = "www.ebi.ac.uk"

    tok = _http.set_active_outer_timeout(30)
    try:
        t_normal = _http.build_request_timeout(host)
        assert t_normal.total == 10.0
        assert t_normal.sock_connect == 5.0

        t_remaining = _http.build_request_timeout(host, remaining_outer=3.5)
        assert t_remaining.total == 3.5
        assert t_remaining.sock_connect == 3.5

        limiter.record_timeout(host)
        limiter.record_timeout(host)
        t_degraded = _http.build_request_timeout(host)
        assert t_degraded.total == 5.0
        assert t_degraded.sock_connect == 5.0
    finally:
        _http.reset_active_outer_timeout(tok)

    tok_small = _http.set_active_outer_timeout(7)
    try:
        limiter.record_success(host)
        t_small = _http.build_request_timeout(host)
        assert t_small.total == 7.0
        assert t_small.sock_connect == 5.0
    finally:
        _http.reset_active_outer_timeout(tok_small)


def test_orchestrator_fast_fail_degraded_db_skips_retry_and_recovers(monkeypatch) -> None:
    from models.settings import DatabaseConfig
    from models.source import BoundingBox, SourceRectangle
    from services import verification_orchestrator as orch

    limiter = RateLimiter()
    monkeypatch.setattr(orch, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    events: list[tuple[str, dict[str, Any]]] = []

    async def broadcast(event_type, data):
        events.append((event_type, data))

    async def send_log(*args, **kwargs):
        pass

    async def fake_parse(text, **kwargs):
        return _source()

    monkeypatch.setattr(orch.manager, "broadcast", broadcast)
    monkeypatch.setattr(orch.manager, "send_log", send_log)
    monkeypatch.setattr(orch, "extract_source_fields", fake_parse)

    base = settings_store.get_current_settings()
    enabled = [DatabaseConfig(id="europe_pmc", name="Europe PMC", enabled=True)]
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(
            update={
                "databases": enabled,
                "search_timeout": 20,
                "strong_match_enabled": False,
            }
        ),
    )

    seen_outer_timeouts: list[float | None] = []
    should_timeout = True

    async def fake_epmc(parsed):
        seen_outer_timeouts.append(_http._active_outer_timeout.get())
        if should_timeout:
            raise asyncio.TimeoutError
        return None

    monkeypatch.setattr(orch, "_verifier_registry", lambda: {"europe_pmc": ("Europe PMC", fake_epmc)})

    def make_rect(sid: str) -> SourceRectangle:
        return SourceRectangle(
            id=sid,
            pdf_id="a" * 16,
            bbox=BoundingBox(x0=0, y0=0, x1=1, y1=1, page=0),
            text="Smith, J. (2021). Deep Learning Paper. Nature.",
            status="approved",
        )

    store: dict[str, dict[str, Any]] = {"a" * 16: {}}

    # Source 1: main pass times out (streak=1, outer=20s) -> retry pass runs (outer=5s) ->
    # times out again (streak=2 -> degraded!) with combined error message.
    asyncio.run(orch._verify_source("a" * 16, make_rect("s1"), store, 0, "j1"))
    assert seen_outer_timeouts == [20, 5]
    assert limiter.is_degraded("www.ebi.ac.uk")
    s1_checked = [d for t, d in events if t == "verify_db_checked" and d["source_id"] == "s1"]
    assert s1_checked[-1]["error_message"] == "Timeout after 20s (retry 5s)"

    # Source 2: enters already degraded -> fast-fails with outer=5s and SKIPS retry pass!
    seen_outer_timeouts.clear()
    asyncio.run(orch._verify_source("a" * 16, make_rect("s2"), store, 1, "j2"))
    assert seen_outer_timeouts == [5]
    s2_checked = [d for t, d in events if t == "verify_db_checked" and d["source_id"] == "s2"]
    assert s2_checked[-1]["error_message"] == "Timeout after 5s (fast-fail)"

    # Source 3: Europe PMC recovers -> fast-fail probe succeeds and immediately heals!
    should_timeout = False
    seen_outer_timeouts.clear()
    asyncio.run(orch._verify_source("a" * 16, make_rect("s3"), store, 2, "j3"))
    assert seen_outer_timeouts == [5]
    assert not limiter.is_degraded("www.ebi.ac.uk")

    # Source 4: back to normal 20s outer timeout!
    seen_outer_timeouts.clear()
    asyncio.run(orch._verify_source("a" * 16, make_rect("s4"), store, 3, "j4"))
    assert seen_outer_timeouts == [20]


def test_orchestrator_skips_retry_when_saturated_match_found_with_strong_match_off(monkeypatch) -> None:
    from models.settings import DatabaseConfig
    from models.source import BoundingBox, SourceRectangle
    from models.verification_result import MatchDetails, MatchResult
    from services import verification_orchestrator as orch

    limiter = RateLimiter()
    monkeypatch.setattr(orch, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    async def noop(*args, **kwargs):
        pass

    async def fake_parse(text, **kwargs):
        return _source()

    monkeypatch.setattr(orch.manager, "broadcast", noop)
    monkeypatch.setattr(orch.manager, "send_log", noop)
    monkeypatch.setattr(orch, "extract_source_fields", fake_parse)

    base = settings_store.get_current_settings()
    enabled = [
        DatabaseConfig(id="openalex", name="OpenAlex", enabled=True),
        DatabaseConfig(id="europe_pmc", name="Europe PMC", enabled=True),
    ]
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(
            update={
                "databases": enabled,
                "search_timeout": 20,
                "strong_match_enabled": False,  # OFF on main pass, yet retry must still skip!
            }
        ),
    )

    epmc_calls = 0

    async def fake_openalex(parsed, api_key=None):
        return MatchResult(
            database="OpenAlex",
            title=parsed.title,
            authors=list(parsed.authors),
            year=parsed.year,
            journal=parsed.journal or "",
            score=1.0,
            raw_score=1.2,
            match_details=MatchDetails(title_similarity=1.0),
        )

    async def fake_epmc(parsed):
        nonlocal epmc_calls
        epmc_calls += 1
        raise asyncio.TimeoutError

    monkeypatch.setattr(
        orch,
        "_verifier_registry",
        lambda: {
            "openalex": ("OpenAlex", fake_openalex),
            "europe_pmc": ("Europe PMC", fake_epmc),
        },
    )

    rect = SourceRectangle(
        id="s1",
        pdf_id="b" * 16,
        bbox=BoundingBox(x0=0, y0=0, x1=1, y1=1, page=0),
        text="Smith, J. (2021). Deep Learning Paper. Nature.",
        status="approved",
    )
    store: dict[str, dict[str, Any]] = {"b" * 16: {}}
    asyncio.run(orch._verify_source("b" * 16, rect, store, 0, "j-sat"))
    assert epmc_calls == 1  # main pass only; retry skipped because OpenAlex already matched 1.0!


def _win_oserror(winerror: int, msg: str) -> OSError:
    if sys.platform == "win32":
        return OSError(22, msg, None, winerror)

    class _CompatWinOSError(OSError):
        pass

    err = _CompatWinOSError(22, msg)
    err.winerror = winerror  # type: ignore[attr-defined]
    return err


def test_open_library_serializes_in_flight_requests(monkeypatch) -> None:
    limiter = RateLimiter()
    limiter._rates["openlibrary.org"] = 0.0
    monkeypatch.setattr(open_library, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "rate_limiter", limiter)

    in_flight = 0
    max_in_flight = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.03)
            return _FakeResponse(
                200,
                {
                    "docs": [
                        {
                            "title": "Deep Learning Paper",
                            "author_name": ["Smith, J."],
                            "first_publish_year": 2021,
                            "key": "/works/OL1W",
                        }
                    ]
                },
            )
        finally:
            in_flight -= 1

    monkeypatch.setattr(open_library, "get_session", lambda: _AsyncFakeSession(handler))

    async def scenario():
        return await asyncio.gather(*(open_library.search(_source()) for _ in range(3)))

    results = asyncio.run(scenario())
    assert max_in_flight == 1
    assert all(r is not None and r.score >= 0.8 for r in results)


def test_open_library_retries_once_on_winerror_64_and_succeeds(monkeypatch) -> None:
    import aiohttp
    from aiohttp.client_reqrep import ConnectionKey

    limiter = RateLimiter()
    limiter._rates["openlibrary.org"] = 0.0
    monkeypatch.setattr(open_library, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "_TRANSIENT_CONN_RETRY_DELAY_SECONDS", 0.0)

    key = ConnectionKey("openlibrary.org", 443, True, True, None, None, None)
    calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise aiohttp.ClientConnectorError(
                key, _win_oserror(64, "Belirtilen ağ adı artık geçersiz")
            )
        return _FakeResponse(
            200,
            {
                "docs": [
                    {
                        "title": "Deep Learning Paper",
                        "author_name": ["Smith, J."],
                        "first_publish_year": 2021,
                        "key": "/works/OL2W",
                    }
                ]
            },
        )

    monkeypatch.setattr(open_library, "get_session", lambda: _AsyncFakeSession(handler))
    res = asyncio.run(open_library.search(_source()))
    assert calls == 2
    assert res is not None and res.score >= 0.8


def test_open_library_conn_retry_limits_and_exclusions(monkeypatch) -> None:
    import errno
    import aiohttp
    from aiohttp.client_reqrep import ConnectionKey

    limiter = RateLimiter()
    limiter._rates["openlibrary.org"] = 0.0
    monkeypatch.setattr(open_library, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "_TRANSIENT_CONN_RETRY_DELAY_SECONDS", 0.0)

    key = ConnectionKey("openlibrary.org", 443, True, True, None, None, None)

    # 1. Persistent WinError 64 retries at most once (2 total attempts), then raises.
    calls = 0

    async def always_win64(url: str, params, headers) -> _FakeResponse:
        nonlocal calls
        calls += 1
        raise aiohttp.ClientConnectorError(
            key, _win_oserror(64, "Belirtilen ağ adı artık geçersiz")
        )

    monkeypatch.setattr(open_library, "get_session", lambda: _AsyncFakeSession(always_win64))
    with pytest.raises(aiohttp.ClientConnectorError):
        asyncio.run(open_library.search(_source()))
    assert calls == 2

    # 2. WinError 121 (connect timeout) must NOT retry inline (1 attempt only).
    calls = 0

    async def always_win121(url: str, params, headers) -> _FakeResponse:
        nonlocal calls
        calls += 1
        raise aiohttp.ClientConnectorError(
            key, _win_oserror(121, "Semafor zaman aşımı süresi geçildi")
        )

    monkeypatch.setattr(open_library, "get_session", lambda: _AsyncFakeSession(always_win121))
    with pytest.raises(aiohttp.ClientConnectorError):
        asyncio.run(open_library.search(_source()))
    assert calls == 1

    # 3. ConnectionRefusedError must NOT retry inline (1 attempt only).
    calls = 0

    async def always_refused(url: str, params, headers) -> _FakeResponse:
        nonlocal calls
        calls += 1
        raise aiohttp.ClientConnectorError(
            key, ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        )

    monkeypatch.setattr(open_library, "get_session", lambda: _AsyncFakeSession(always_refused))
    with pytest.raises(aiohttp.ClientConnectorError):
        asyncio.run(open_library.search(_source()))
    assert calls == 1

    # 4. Degraded host fast-fails without inline retry even on WinError 64.
    limiter.record_timeout("openlibrary.org")
    limiter.record_timeout("openlibrary.org")
    assert limiter.is_degraded("openlibrary.org")
    calls = 0
    monkeypatch.setattr(open_library, "get_session", lambda: _AsyncFakeSession(always_win64))
    with pytest.raises(aiohttp.ClientConnectorError):
        asyncio.run(open_library.search(_source()))
    assert calls == 1


def test_get_with_429_retry_retries_once_on_server_disconnected_without_double_hook(
    monkeypatch,
) -> None:
    import aiohttp

    limiter = RateLimiter()
    limiter._rates["api.example.org"] = 0.0
    monkeypatch.setattr(_http, "rate_limiter", limiter)
    monkeypatch.setattr(_http, "_TRANSIENT_CONN_RETRY_DELAY_SECONDS", 0.0)

    calls = 0
    hook_calls = 0

    async def handler(url: str, params, headers) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise aiohttp.ServerDisconnectedError("stale keep-alive closed")
        return _FakeResponse(200, {"ok": True})

    def before_hook() -> None:
        nonlocal hook_calls
        hook_calls += 1

    async def handle_resp(resp: _FakeResponse) -> dict[str, Any]:
        return await resp.json()

    result = asyncio.run(
        _http.get_with_429_retry(
            _AsyncFakeSession(handler),  # type: ignore[arg-type]
            "https://api.example.org/search",
            host="api.example.org",
            before_first_attempt=before_hook,
            handle_response=handle_resp,  # type: ignore[arg-type]
        )
    )
    assert result == {"ok": True}
    assert calls == 2
    assert hook_calls == 1


