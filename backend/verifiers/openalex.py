"""OpenAlex API verifier - free, comprehensive academic search."""

from typing import Any

import aiohttp
from models.source import ParsedSource
from models.verification_result import MatchResult
from services.match_scorer import score_match
from services.search_settings import get_polite_pool_email
from services.search_urls import build_search_url

from verifiers._http import (
    UnauthorizedError,
    build_headers,
    check_unauthorized_cooldown,
    fetch_with_year_fallback,
    get_session,
    get_with_429_retry,
    raise_for_unexpected_status,
    read_json_dict,
    record_unauthorized_cooldown,
    select_best_match,
)

OPENALEX_API = "https://api.openalex.org/works"
_HOST = "api.openalex.org"
_UNAUTHORIZED_COOLDOWN_SEC = 3600.0
_UNAUTHORIZED_HINT = (
    "OpenAlex rejected the API key. Update it in Settings → API Keys."
)


async def search(source: ParsedSource, api_key: str | None = None) -> MatchResult | None:
    """Search OpenAlex by title only.

    Title-only queries produce better, more targeted results. The extracted
    fields (authors, year, journal) are used for *scoring*, not querying.
    A ±1-year publication-date filter is added when the source year is known.

    Two independent identification paths, both optional:
    - ``mailto`` query param when the user has set ``polite_pool_email`` —
      the legacy polite-pool tag, still accepted by the anonymous tier.
    - ``api_key`` query param when the user has issued a key at
      https://openalex.org/settings/api — the modern auth path that lifts
      rate limits and is the documented mechanism going forward. Free to
      register; we send it verbatim, never embedded in mailto.
    """
    query = (source.title or "").strip()
    if not query:
        return None

    params: dict[str, str] = {
        "search": query,
        "per_page": "5",
    }
    polite_email = get_polite_pool_email()
    if polite_email:
        params["mailto"] = polite_email
    if api_key:
        clean_key = api_key.strip()
        if clean_key:
            params["api_key"] = clean_key

    # Year-range filter: keeps only works published within ±1 year of the
    # citation year, which is usually enough to exclude other editions.
    if source.year:
        params["filter"] = (
            f"from_publication_date:{source.year - 1}-01-01,"
            f"to_publication_date:{source.year + 1}-12-31"
        )

    session = get_session()
    return await fetch_with_year_fallback(
        lambda p: _fetch_best_match(session, p, source),
        params,
        {"filter"},
    )


async def _fetch_best_match(
    session: aiohttp.ClientSession,
    params: dict[str, str],
    source: ParsedSource,
) -> MatchResult | None:
    """Execute one OpenAlex request and return the highest-scoring match."""
    api_key = params.get("api_key")
    has_key = bool(api_key)
    if has_key:
        check_unauthorized_cooldown(_HOST, api_key, _UNAUTHORIZED_HINT)

    async def _handle_response(resp: aiohttp.ClientResponse) -> MatchResult | None:
        if has_key and resp.status in (401, 403):
            record_unauthorized_cooldown(_HOST, api_key, _UNAUTHORIZED_COOLDOWN_SEC)
            raise UnauthorizedError(_HOST, detail=_UNAUTHORIZED_HINT, status=resp.status)
        raise_for_unexpected_status(_HOST, resp)
        if resp.status != 200:
            return None
        data = await read_json_dict(_HOST, resp)
        results = data.get("results") or []
        return select_best_match(results, lambda item: _item_to_match(item, source))

    # Daily-budget 429s carry a multi-hour Retry-After (> 4 s) and park
    # immediately; brief per-second burst 429s retry inline with soft backoff.
    return await get_with_429_retry(
        session,
        OPENALEX_API,
        host=_HOST,
        params=params,
        headers=build_headers(),
        handle_response=_handle_response,
    )


def _item_to_match(item: dict[str, Any], source: ParsedSource) -> MatchResult | None:
    title = item.get("display_name") or item.get("title") or ""

    authors = []
    for authorship in item.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author") or {}
        if not isinstance(author, dict):
            continue
        name = author.get("display_name") or ""
        if name:
            authors.append(name)

    year = item.get("publication_year")
    doi = (item.get("doi") or "").replace("https://doi.org/", "")

    primary_location = item.get("primary_location") or {}
    if not isinstance(primary_location, dict):
        primary_location = {}
    source_info = primary_location.get("source") or {}
    if not isinstance(source_info, dict):
        source_info = {}
    journal = source_info.get("display_name") or ""

    # Prefer the publisher landing page over the opaque OpenAlex work ID.
    work_id = item.get("id")
    url = (
        primary_location.get("landing_page_url")
        or (f"https://doi.org/{doi}" if doi else "")
        or (str(work_id) if work_id else "")
    )

    biblio = item.get("biblio", {}) or {}
    volume = biblio.get("volume") or None
    issue = biblio.get("issue") or None
    first_page = biblio.get("first_page") or ""
    last_page = biblio.get("last_page") or ""
    if first_page and last_page:
        pages = f"{first_page}-{last_page}"
    else:
        pages = first_page or last_page or None

    publisher = source_info.get("host_organization_name", "") or ""
    issn_list = [
        s for s in (source_info.get("issn") or []) if isinstance(s, str) and s
    ]
    issn_l = source_info.get("issn_l")
    if issn_l and issn_l not in issn_list:
        issn_list.insert(0, issn_l)

    search_query = source.title or (source.raw_text[:100] if source.raw_text else "")
    candidate = {
        "database": "OpenAlex",
        "title": title,
        "authors": authors,
        "year": year,
        "doi": doi,
        "journal": journal,
        "url": url,
        "search_url": build_search_url("OpenAlex", search_query),
        "volume": volume,
        "issue": issue,
        "pages": pages,
        "publisher": publisher,
        "document_type": item.get("type", "") or "",
        "language": item.get("language", "") or "",
        "issn": issn_list,
    }

    return score_match(source, candidate)
