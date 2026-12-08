"""Open Library API verifier - Internet Archive's open book catalog.

Open Library covers 20M+ edition records with strong book/monograph coverage.
No API key required.

Open Library indexes books, not articles, so its search index does not
contain DOIs. We don't try a DOI lookup — it would burn a request on a
field the schema doesn't expose. Article-DOI sources should match against
Crossref / OpenAlex / Europe PMC instead.
"""

import asyncio
import time

import aiohttp
from models.source import ParsedSource
from models.verification_result import MatchResult
from scrapers.rate_limiter import rate_limiter
from services.match_scorer import score_match
from services.search_urls import build_search_url

from verifiers._http import (
    _DEFAULT_MAX_CONN_RETRIES,
    acquire_or_rate_limited,
    build_headers,
    build_request_timeout,
    check_parked_url,
    check_rate_limit,
    get_session,
    raise_for_unexpected_status,
    read_json_dict,
    remaining_outer_budget,
    select_best_match,
    transient_connection_retry_delay,
)

SEARCH_API = "https://openlibrary.org/search.json"
# Pacing comes from the per-host rate in scrapers/rate_limiter.py. Waiting
# longer than this for a slot reports "rate_limited" instead of eating the
# whole per-database search timeout.
_PACING_MAX_WAIT_SECONDS = 8.0
_HOST = "openlibrary.org"


async def search(source: ParsedSource) -> MatchResult | None:
    """Search Open Library by title.

    Errors propagate to the orchestrator so they're surfaced as
    ``db_status: "error"`` rather than silently ``not_found``.
    """
    query = (source.title or "").strip()
    if not query:
        return None

    session = get_session()
    return await _search_query(session, {"title": query}, source)


async def _search_query(
    session: aiohttp.ClientSession,
    params: dict[str, str],
    source: ParsedSource,
) -> MatchResult | None:
    """Execute an Open Library search and return the best match."""
    params = {**params, "limit": "5", "fields": "title,author_name,first_publish_year,isbn,key,publisher"}

    check_parked_url(SEARCH_API)
    call_started = time.monotonic()
    conn_retries_left = _DEFAULT_MAX_CONN_RETRIES

    async with rate_limiter.concurrency_slot(_HOST):
        while True:
            await acquire_or_rate_limited(_HOST, _PACING_MAX_WAIT_SECONDS)
            try:
                async with session.get(
                    SEARCH_API,
                    params=params,
                    headers=build_headers(),
                    timeout=build_request_timeout(
                        _HOST,
                        remaining_outer=remaining_outer_budget(call_started),
                    ),
                ) as resp:
                    check_rate_limit(resp)
                    raise_for_unexpected_status(_HOST, resp)
                    if resp.status != 200:
                        return None
                    data = await read_json_dict(_HOST, resp)
                    docs = data.get("docs") or []
                    return select_best_match(docs, lambda item: _item_to_match(item, source))
            except Exception as exc:  # noqa: BLE001
                retry_delay = transient_connection_retry_delay(
                    _HOST,
                    exc,
                    retries_left=conn_retries_left,
                    call_started=call_started,
                )
                if retry_delay is not None:
                    conn_retries_left -= 1
                    if retry_delay > 0:
                        await asyncio.sleep(retry_delay)
                    continue
                raise


def _item_to_match(item: dict, source: ParsedSource) -> MatchResult | None:
    title = item.get("title") or ""

    authors = item.get("author_name") or []
    if not isinstance(authors, list):
        authors = []
    else:
        authors = [str(a) for a in authors if a]

    year = None
    pub_year = item.get("first_publish_year")
    if pub_year:
        try:
            year = int(pub_year)
        except (ValueError, TypeError):
            pass

    # Open Library doesn't store DOIs directly
    doi = ""

    # Build URL from the work key
    key = item.get("key") or ""
    url = f"https://openlibrary.org{key}" if key else ""

    publishers = item.get("publisher") or []
    if not isinstance(publishers, list):
        publishers = []
    publisher = next((str(p) for p in publishers if p), "")
    # journal is a no-op for books; keep field present so scoring sees ""
    journal = ""

    raw_isbns = item.get("isbn", []) or []
    isbn_list = [s for s in raw_isbns if isinstance(s, str) and s]

    search_query = source.title or source.raw_text[:100]
    candidate = {
        "database": "Open Library",
        "title": title,
        "authors": authors,
        "year": year,
        "doi": doi,
        "journal": journal,
        "url": url,
        "search_url": build_search_url("Open Library", search_query),
        "publisher": publisher,
        "document_type": "book",
        "isbn": isbn_list,
    }

    return score_match(source, candidate)
