"""OpenAlex API verifier - free single-record DOI lookup + budgeted title search."""

from typing import Any
from urllib.parse import quote

import aiohttp
from models.source import ParsedSource
from models.verification_result import MatchResult
from services.match_scorer import score_match
from services.scoring_constants import DOI_MATCH_MIN_SCORE
from services.search_settings import get_polite_pool_email
from services.search_urls import build_search_url

from verifiers._http import (
    RateLimitedError,
    UnauthorizedError,
    UpstreamError,
    build_headers,
    check_unauthorized_cooldown,
    get_session,
    get_with_429_retry,
    parse_retry_after,
    raise_for_unexpected_status,
    read_json_dict,
    record_unauthorized_cooldown,
    select_best_match,
)

OPENALEX_API = "https://api.openalex.org/works"
_HOST = "api.openalex.org"
# Separate park key for free single-record lookups (/works/https://doi.org/{doi})
# so an exhausted daily search budget on `api.openalex.org` does not block free
# DOI lookups, which OpenAlex continues serving for $0.00.
_SINGLE_PARK_KEY = "api.openalex.org:single"
# OpenAlex bills search requests ($0.001/call) identically regardless of
# per_page, so requesting 10 candidates in a single unfiltered query lets
# score_match disambiguate editions/years without a second paid fallback call.
_OPENALEX_PER_PAGE = 10
# Limit response fields to the subset `_item_to_match` actually reads, skipping
# bulky abstract_inverted_index / referenced_works / topics / concepts blobs.
_OPENALEX_SELECT = (
    "id,display_name,title,authorships,publication_year,"
    "doi,primary_location,biblio,type,language"
)
_DAILY_BUDGET_DEFAULT_PARK_SECONDS = 900.0
_UNAUTHORIZED_COOLDOWN_SEC = 3600.0
_UNAUTHORIZED_HINT = (
    "OpenAlex rejected the API key. Update it in Settings → API Keys."
)


def _auth_params(api_key: str | None) -> dict[str, str]:
    """Build optional OpenAlex identification params (mailto and/or api_key)."""
    params: dict[str, str] = {}
    polite_email = get_polite_pool_email()
    if polite_email:
        params["mailto"] = polite_email
    if api_key:
        clean_key = api_key.strip()
        if clean_key:
            params["api_key"] = clean_key
    return params


def _normalize_doi(raw_doi: str) -> str:
    """Strip common URL/prefix wrappers from a DOI before path interpolation."""
    doi = (raw_doi or "").strip()
    for prefix in (
        "https://doi.org/",
        "http://doi.org/",
        "https://dx.doi.org/",
        "http://dx.doi.org/",
        "doi:",
    ):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix) :].strip()
            break
    return doi


async def _inspect_openalex_429(resp: aiohttp.ClientResponse) -> float | None:
    """Return immediate park duration (seconds) if a 429 indicates daily budget exhaustion.

    OpenAlex signals daily credit exhaustion ($0.10/day anonymous, $1.00/day
    free key) with ``reason: "daily_budget"`` in the JSON body and/or
    ``X-RateLimit-Reset`` / long ``Retry-After`` headers. Returning a park
    duration causes ``get_with_429_retry`` to park immediately with zero
    inline retries, whereas per-second burst 429s return ``None`` and retry.
    """
    retry_after = parse_retry_after(resp.headers.get("Retry-After"))
    reset = parse_retry_after(resp.headers.get("X-RateLimit-Reset"))
    remaining_hdr = (resp.headers.get("X-RateLimit-Remaining") or "").strip()

    is_daily_budget = False
    try:
        body = await resp.json(content_type=None)
    except Exception:  # noqa: BLE001
        body = None

    if isinstance(body, dict):
        reason = str(body.get("reason") or "").strip().lower()
        err_text = f"{body.get('error', '')} {body.get('message', '')}".lower()
        if (
            reason == "daily_budget"
            or "daily" in reason
            or "budget" in reason
            or "insufficient" in err_text
            or (
                "daily" in err_text
                and any(tok in err_text for tok in ("budget", "credit", "limit", "exhaust"))
            )
        ):
            is_daily_budget = True

    if not is_daily_budget and remaining_hdr in {"0", "0.0", "0.00"} and reset and reset > 4.0:
        is_daily_budget = True

    if not is_daily_budget:
        return None

    if retry_after is not None and retry_after > 0:
        return retry_after
    if reset is not None and reset > 0:
        return reset
    return _DAILY_BUDGET_DEFAULT_PARK_SECONDS


async def search_by_doi(
    source: ParsedSource, api_key: str | None = None
) -> MatchResult | None:
    """Free single-record DOI lookup via ``/works/https://doi.org/{doi}``.

    Costs $0.00 against OpenAlex's daily budget and keeps working even after
    the daily search budget ($0.10 anon / $1.00 free key) is exhausted.
    """
    clean_doi = _normalize_doi(source.doi or "")
    if not clean_doi:
        return None

    params = {
        "select": _OPENALEX_SELECT,
        **_auth_params(api_key),
    }
    key = params.get("api_key")
    has_key = bool(key)
    if has_key:
        check_unauthorized_cooldown(_HOST, key, _UNAUTHORIZED_HINT)

    url = f"{OPENALEX_API}/https://doi.org/{quote(clean_doi, safe='/')}"
    session = get_session()

    async def _handle_response(resp: aiohttp.ClientResponse) -> MatchResult | None:
        if has_key and resp.status in (401, 403):
            record_unauthorized_cooldown(_HOST, key, _UNAUTHORIZED_COOLDOWN_SEC)
            raise UnauthorizedError(_HOST, detail=_UNAUTHORIZED_HINT, status=resp.status)
        raise_for_unexpected_status(_HOST, resp)
        if resp.status != 200:
            return None
        data = await read_json_dict(_HOST, resp)
        return _item_to_match(data, source)

    return await get_with_429_retry(
        session,
        url,
        host=_HOST,
        park_key=_SINGLE_PARK_KEY,
        params=params or None,
        headers=build_headers(),
        handle_response=_handle_response,
    )


async def search(source: ParsedSource, api_key: str | None = None) -> MatchResult | None:
    """Search OpenAlex — free single-record DOI lookup first, then single title search.

    1. When ``source.doi`` is present, attempts a free single-record lookup
       (``/works/https://doi.org/{doi}`` — $0.00, works even when the daily
       search budget is exhausted). Returns immediately if the DOI resolves
       above ``DOI_MATCH_MIN_SCORE``.
    2. Otherwise runs a single title-only search (``per_page=10``, $0.001/call)
       without a hard year filter or second year-fallback call, letting
       ``score_match`` pick the best edition/year from the top 10 candidates
       and capping spend at 1 search call per citation.

    Two independent identification paths, both optional:
    - ``mailto`` query param when the user has set ``polite_pool_email``.
    - ``api_key`` query param when the user has issued a key at
      https://openalex.org/settings/api ($1/day free budget ≈ 1,000 searches
      vs. $0.10/day ≈ 100 searches anonymous).
    """
    doi_result: MatchResult | None = None
    if source.doi:
        try:
            doi_result = await search_by_doi(source, api_key=api_key)
        except UpstreamError:
            if not (source.title or "").strip():
                raise
            doi_result = None
        if doi_result and doi_result.score >= DOI_MATCH_MIN_SCORE:
            return doi_result

    query = (source.title or "").strip()
    if not query:
        return doi_result

    params: dict[str, str] = {
        "search": query,
        "per_page": str(_OPENALEX_PER_PAGE),
        "select": _OPENALEX_SELECT,
        **_auth_params(api_key),
    }

    session = get_session()
    try:
        title_result = await _fetch_best_match(session, params, source)
    except RateLimitedError:
        # Preserve a low-scoring DOI hit if paid search is out of daily budget.
        if doi_result is not None:
            return doi_result
        raise

    if title_result and (doi_result is None or title_result.raw_score > doi_result.raw_score):
        return title_result
    return doi_result


async def _fetch_best_match(
    session: aiohttp.ClientSession,
    params: dict[str, str],
    source: ParsedSource,
) -> MatchResult | None:
    """Execute one OpenAlex search request and return the highest-scoring match."""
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
        return select_best_match(
            results,
            lambda item: _item_to_match(item, source),
            limit=_OPENALEX_PER_PAGE,
        )

    # Daily-budget 429s carry reason="daily_budget" / X-RateLimit-Reset /
    # multi-hour Retry-After (> 4 s) and park immediately; brief per-second
    # burst 429s retry inline with soft backoff.
    return await get_with_429_retry(
        session,
        OPENALEX_API,
        host=_HOST,
        params=params,
        headers=build_headers(),
        inspect_429=_inspect_openalex_429,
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
