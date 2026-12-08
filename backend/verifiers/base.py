"""BASE (Bielefeld Academic Search Engine) verifier.

Implements the BASE HTTP Interface v1.29 (April 2026):
https://www.base-search.net/about/download/base_interface.pdf

BASE indexes ~470M documents from 12,100+ open-access repositories and is
particularly strong on non-English / repository-only sources that Crossref,
PubMed, and the other Tier-1 verifiers miss.

Auth: ``apikey`` is **mandatory** per the spec. BASE issues keys on
request via https://www.base-search.net/about/en/contact.php (select
"Access BASE's HTTP API"). BASE support has confirmed the key is the
sole credential — IP allowlisting is not required. The misleading
``"Access denied for IP address ..."`` body BASE returns on key-less
requests is documented in the spec's error list (page 13) and means
"no usable key", not "your IP is blocked".

Spec-imposed limits this verifier respects:
- ``query``: max 1000 characters
- ``hits``: max 120 (we use 5)
- 1 request per second (handled by ``rate_limiter``)

The year filter goes inside the ``query`` (e.g. ``dcyear:[2020 TO 2024]``)
because the spec lists no separate ``filter=`` parameter for PerformSearch.
"""

from typing import Any

import aiohttp
from models.source import ParsedSource
from models.verification_result import MatchResult
from services.match_scorer import score_match
from services.scoring_constants import HIGH_PARSE_CONFIDENCE_THRESHOLD
from services.search_urls import build_search_url

from verifiers._http import (
    UnauthorizedError,
    UpstreamError,
    build_headers,
    check_unauthorized_cooldown,
    get_session,
    get_with_429_retry,
    raise_for_unexpected_status,
    read_json_dict,
    record_unauthorized_cooldown,
    select_best_match,
    strip_phrase_chars,
)
from verifiers.crossref import _extract_family_name
from utils.doi_extractor import normalize_doi

BASE_API = "https://api.base-search.net/cgi-bin/BaseHttpSearchInterface.fcgi"
_HOST = "api.base-search.net"
_MAX_QUERY_CHARS = 1000  # spec limit on the ``query`` parameter
# BASE HTTP Interface v1.29 enforces a 1 req/s ceiling; 1.1 s adds 100 ms
# headroom for cold-TLS + keep-alive jitter under concurrent verification.
_BASE_PACE_SECONDS = 1.1

# Once BASE rejects this process for IP/auth, suppress further outbound
# requests for an hour so we don't hammer their API on every source.
# Surfaces UnauthorizedError immediately during the cooldown.
_UNAUTHORIZED_COOLDOWN_SEC = 3600.0


def _coerce_str(value: Any) -> str:
    """Return the first non-empty string in a list, or the value itself."""
    if isinstance(value, list):
        for item in value:
            if item not in (None, ""):
                return str(item)
        return ""
    return str(value) if value not in (None, "") else ""


def _coerce_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x) for x in value if x]
    if isinstance(value, str) and value:
        return [value]
    return []


async def search(source: ParsedSource, api_key: str | None = None) -> MatchResult | None:
    """Search BASE by title (and first-author surname when available).

    Builds a SOLR-style query against ``dctitle`` (and optionally ``dccreator``
    and a ``dcyear:[..]`` range), bounded to ``_MAX_QUERY_CHARS``. Tries the
    year-restricted variant first; if that returns no hits, retries once
    without the year restriction.
    """
    if not api_key:
        # ``apikey`` is mandatory per the spec — without it BASE returns the
        # "Access denied" body. Skip the round-trip; orchestrator paints
        # ``no_match`` like any other empty result.
        return None

    title = strip_phrase_chars(source.title or "")
    if not title:
        return None

    # Solr phrase query on dctitle. Add a dccreator surname filter when parse
    # confidence is high — keeps the result set targeted on common titles like
    # "Introduction" while still falling back to bare dctitle if no hit.
    bare_title_query = f'dctitle:"{title}"'
    if len(bare_title_query) > _MAX_QUERY_CHARS:
        # Title alone exceeds the spec's 1000-char ceiling. Drop the request
        # rather than send a query BASE will reject with 400.
        return None

    query_parts = [bare_title_query]
    if source.authors and source.parse_confidence >= HIGH_PARSE_CONFIDENCE_THRESHOLD:
        first = strip_phrase_chars(_extract_family_name(source.authors[0] or ""))
        if first and len(first) > 1:
            query_parts.append(f'dccreator:"{first}"')
    base_query = " AND ".join(query_parts)
    if len(base_query) > _MAX_QUERY_CHARS:
        base_query = bare_title_query

    query_with_year = base_query
    if source.year:
        candidate = f"{base_query} AND dcyear:[{source.year - 1} TO {source.year + 1}]"
        if len(candidate) <= _MAX_QUERY_CHARS:
            query_with_year = candidate

    base_params: dict[str, str] = {
        "func": "PerformSearch",
        "format": "json",
        "hits": "5",
        "apikey": api_key,
    }

    session = get_session()
    tried: list[str] = []
    for q in (query_with_year, base_query, bare_title_query):
        if q in tried:
            continue
        tried.append(q)
        result = await _fetch_best_match(session, {**base_params, "query": q}, source)
        if result is not None:
            return result
    return None


_UNAUTHORIZED_HINT = (
    "BASE rejected the request. Verify your API key in Settings -> API Keys. "
    "If you don't have one, request access at "
    "https://www.base-search.net/about/en/contact.php (\"Access BASE's HTTP API\")."
)


async def _fetch_best_match(
    session: aiohttp.ClientSession,
    params: dict[str, str],
    source: ParsedSource,
) -> MatchResult | None:
    """Execute one BASE request and return the highest-scoring hit."""
    api_key = params.get("apikey")
    check_unauthorized_cooldown(_HOST, api_key, _UNAUTHORIZED_HINT)

    async def _handle_response(resp: aiohttp.ClientResponse) -> MatchResult | None:
        if resp.status in (401, 403):
            record_unauthorized_cooldown(_HOST, api_key, _UNAUTHORIZED_COOLDOWN_SEC)
            raise UnauthorizedError(_HOST, detail=_UNAUTHORIZED_HINT, status=resp.status)
        raise_for_unexpected_status(_HOST, resp)
        if resp.status != 200:
            return None
        data = await read_json_dict(_HOST, resp)

        # BASE returns 200 with a top-level ``error`` key (and no ``response``)
        # for any spec-listed error — see the table on page 13 of the
        # interface guide. "Access denied" maps to UnauthorizedError; the
        # rest (malformed query, missing func, repository not found, system
        # maintenance, ...) get UpstreamError so the user sees the real
        # cause instead of a misleading no_match.
        if "response" not in data and data.get("error"):
            err = str(data.get("error", "")).strip()
            err_lower = err.lower()
            if "access denied" in err_lower or "ip address" in err_lower:
                record_unauthorized_cooldown(_HOST, api_key, _UNAUTHORIZED_COOLDOWN_SEC)
                raise UnauthorizedError(_HOST, detail=err or _UNAUTHORIZED_HINT, status=200)
            raise UpstreamError(_HOST, 200, err or "BASE returned an error body")

        docs = (data.get("response") or {}).get("docs") or []
        return select_best_match(docs, lambda doc: _doc_to_match(doc, source))

    return await get_with_429_retry(
        session,
        BASE_API,
        host=_HOST,
        params=params,
        headers=build_headers(),
        rate=_BASE_PACE_SECONDS,
        handle_response=_handle_response,
    )


def _doc_to_match(doc: dict[str, Any], source: ParsedSource) -> MatchResult | None:
    title = _coerce_str(doc.get("dctitle"))
    if not title:
        return None

    authors = _coerce_list(doc.get("dccreator"))

    year_raw = _coerce_str(doc.get("dcyear"))
    year: int | None = None
    if year_raw:
        try:
            year = int(year_raw[:4])
        except ValueError:
            year = None

    raw_doi = _coerce_str(doc.get("dcdoi"))
    doi = normalize_doi(raw_doi) if raw_doi else ""
    journal = _coerce_str(doc.get("dcsource"))

    # dclink can be a string (sometimes ;-separated) or a list of URLs.
    # Only accept actual http(s) URLs from dcidentifier so opaque URNs/OAI IDs
    # don't suppress the https://doi.org/{doi} fallback.
    url = ""
    for candidate_field in (doc.get("dclink"), doc.get("dcidentifier")):
        candidates = candidate_field if isinstance(candidate_field, list) else (
            [p.strip() for p in candidate_field.split(";")] if isinstance(candidate_field, str) else []
        )
        for item in candidates:
            if isinstance(item, str) and item.lower().startswith(("http://", "https://")):
                url = item.strip()
                break
        if url:
            break
    if not url and doi:
        url = f"https://doi.org/{doi}"

    publisher = _coerce_str(doc.get("dcpublisher"))
    document_type = _coerce_str(doc.get("dctype"))
    language = _coerce_str(doc.get("dclanguage"))
    issn_list = _coerce_list(doc.get("dcissn"))
    isbn_list = _coerce_list(doc.get("dcisbn"))

    search_query = source.title or (source.raw_text[:100] if source.raw_text else "")
    candidate = {
        "database": "BASE",
        "title": title,
        "authors": authors,
        "year": year,
        "doi": doi,
        "journal": journal,
        "url": url,
        "search_url": build_search_url("BASE", search_query),
        "publisher": publisher,
        "document_type": document_type,
        "language": language,
        "issn": issn_list,
        "isbn": isbn_list,
    }
    return score_match(source, candidate)
