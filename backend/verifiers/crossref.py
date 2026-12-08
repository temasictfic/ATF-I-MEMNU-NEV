"""Crossref API verifier - DOI lookup and bibliographic search."""

import asyncio
import contextvars
import re
import time
from typing import Any
from urllib.parse import quote

import aiohttp
from models.source import ParsedSource
from models.verification_result import MatchResult
from scrapers.rate_limiter import rate_limiter
from services.match_scorer import score_match
from services.scoring_constants import (
    DOI_MATCH_MIN_SCORE,
    HIGH_PARSE_CONFIDENCE_THRESHOLD,
    TITLE_MATCH_THRESHOLD,
)
from services.search_settings import (
    get_polite_pool_email,
    get_search_timeout_seconds,
)
from services.search_urls import build_search_url

from verifiers._http import (
    RateLimitedError,
    UpstreamError,
    build_headers,
    build_request_timeout,
    check_parked_url,
    get_session,
    parse_retry_after,
    raise_for_unexpected_status,
    read_json_dict,
    select_best_match,
)

CROSSREF_API = "https://api.crossref.org/works"
_HOST = "api.crossref.org"

# Crossref's December 2025 rate-limit regime caps list/query requests at
# 1 req/s (anonymous) and 3 req/s (polite pool with mailto). The polite
# ceiling is still tight for a variant-walking search — 0.35 s leaves
# headroom for Cloudflare's burst shaping without tripping 429s. The
# anonymous path defers to the limiter's conservative 1.0 s default.
_POLITE_POOL_PACE_SECONDS = 0.35
# Single-record DOI lookups hit Crossref's lighter ``single`` pools
# (5 req/s anonymous, 10 req/s polite) while still serialized to 1 in-flight
# request by ``rate_limiter.concurrency_slot``.
_DOI_ANON_PACE_SECONDS = 0.25
_DOI_POLITE_PACE_SECONDS = 0.15
# Inline retry policy for Crossref's transient edge 429s (empty body, no
# Retry-After, 1 s rate-limit bucket). Only sustained 429s across retries —
# or an explicit long Retry-After — park the host globally.
_MAX_429_RETRIES = 2
_RETRY_429_BASE_DELAY_SECONDS = 1.1
_MAX_INLINE_RETRY_AFTER_SECONDS = 4.0
_MIN_RETRY_HTTP_BUDGET_SECONDS = 1.5
_DEFAULT_CROSSREF_PARK_SECONDS = 10.0
# Reserve a small margin under the orchestrator's outer asyncio.wait_for budget
# so Crossref self-times-out with asyncio.TimeoutError (preserving any `best`
# match from earlier variants) instead of being externally cancelled with
# CancelledError and losing `best`.
_TIMEOUT_MARGIN_SECONDS = 0.75
_CROSSREF_ROWS = 5

_search_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "crossref_search_deadline", default=None
)


def _crossref_pace_seconds() -> float | None:
    """Return the per-request pacing to use for the current Crossref query call.

    Returns ``None`` to let the rate limiter fall back to its host default
    (the anonymous-safe 1.0 s) when no contact email is configured. When
    the user has supplied a ``polite_pool_email`` — which we advertise in both
    User-Agent and ``mailto`` — Crossref routes us into the polite pool and we
    can cadence at the faster 0.35 s.
    """
    return _POLITE_POOL_PACE_SECONDS if get_polite_pool_email() else None


def _crossref_doi_pace_seconds() -> float:
    """Return per-request pacing for single-record DOI lookups."""
    return _DOI_POLITE_PACE_SECONDS if get_polite_pool_email() else _DOI_ANON_PACE_SECONDS


async def _crossref_get_json(
    session: aiohttp.ClientSession,
    url: str,
    *,
    params: dict[str, str] | None = None,
    pace: float | None = None,
) -> dict[str, Any] | None:
    """Execute one Crossref GET under the per-host concurrency slot with transient 429 retry."""
    check_parked_url(url)

    req_params = dict(params) if params else {}
    polite_email = get_polite_pool_email()
    if polite_email and "mailto" not in req_params:
        req_params["mailto"] = polite_email

    async with rate_limiter.concurrency_slot(_HOST):
        for attempt in range(_MAX_429_RETRIES + 1):
            check_parked_url(url)
            await rate_limiter.acquire(_HOST, rate=pace)

            got_429 = False
            retry_after: float | None = None
            deadline = _search_deadline.get()
            req_timeout = build_request_timeout(
                _HOST,
                remaining_outer=(
                    (deadline - time.monotonic()) if deadline is not None else None
                ),
            )
            async with session.get(
                url,
                params=req_params or None,
                headers=build_headers(),
                timeout=req_timeout,
            ) as resp:
                if resp.status == 429:
                    got_429 = True
                    retry_after = parse_retry_after(resp.headers.get("Retry-After"))
                else:
                    raise_for_unexpected_status(_HOST, resp)
                    if resp.status != 200:
                        return None
                    return await read_json_dict(_HOST, resp)

            if not got_429:
                return None

            # Explicit long Retry-After: park immediately so sibling sources
            # fail fast instead of queueing behind a long cooldown.
            if (
                retry_after is not None
                and retry_after > _MAX_INLINE_RETRY_AFTER_SECONDS
            ):
                park_seconds = min(retry_after, 900.0)
                rate_limiter.park(_HOST, park_seconds)
                raise RateLimitedError(_HOST, park_seconds, status=429)

            delay = max(
                retry_after if retry_after is not None else 0.0,
                _RETRY_429_BASE_DELAY_SECONDS * (attempt + 1),
            )
            deadline = _search_deadline.get()
            has_budget = (
                deadline is None
                or (deadline - time.monotonic() - delay)
                >= _MIN_RETRY_HTTP_BUDGET_SECONDS
            )

            if attempt < _MAX_429_RETRIES and has_budget:
                # Keep holding the concurrency slot while backing off so queued
                # siblings don't immediately fire into the same 429 window.
                rate_limiter.backoff(_HOST, delay)
                continue

            if attempt >= _MAX_429_RETRIES:
                # Sustained 429 across all retries: park the host globally.
                park_seconds = min(
                    retry_after
                    if retry_after is not None
                    else _DEFAULT_CROSSREF_PARK_SECONDS,
                    900.0,
                )
                rate_limiter.park(_HOST, park_seconds)
                raise RateLimitedError(_HOST, park_seconds, status=429)

            # Out of remaining deadline on a single transient 429: defer the
            # next queued source softly rather than poisoning it with a 10 s park.
            rate_limiter.backoff(_HOST, delay)
            raise RateLimitedError(_HOST, delay, status=429)

    return None


async def search_by_doi(source: ParsedSource) -> MatchResult | None:
    """Direct DOI lookup via Crossref."""
    if not source.doi:
        return None

    session = get_session()
    url = f"{CROSSREF_API}/{quote(source.doi, safe='')}"
    data = await _crossref_get_json(
        session, url, pace=_crossref_doi_pace_seconds()
    )
    if data is None:
        return None
    item = data.get("message") or {}
    return _item_to_match(item, source)


async def search(
    source: ParsedSource,
    *,
    timeout: float | None = None,
) -> MatchResult | None:
    """Search Crossref — tries DOI lookup first, then NER-title search.

    Every search is driven by the NER-extracted title. Author, container-title
    and year filters layer on for disambiguation so a re-edition of the same
    work cannot shadow the originally cited one.
    """
    effective_timeout = (
        float(timeout) if timeout is not None else float(get_search_timeout_seconds())
    )
    deadline = time.monotonic() + max(0.5, effective_timeout - _TIMEOUT_MARGIN_SECONDS)
    deadline_token = _search_deadline.set(deadline)

    try:
        # 1. DOI lookup takes priority — unambiguous when a DOI is present.
        # Retain a low-scoring DOI hit as fallback so a mismatched DOI still
        # surfaces the actual paper it resolves to if title search misses.
        doi_result: MatchResult | None = None
        if source.doi:
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                raise asyncio.TimeoutError
            doi_result = await asyncio.wait_for(search_by_doi(source), timeout=remaining)
            if doi_result and doi_result.score >= DOI_MATCH_MIN_SCORE:
                return doi_result

        # 2. Title-based query. Without a title there is nothing to search with.
        query = (source.title or "").strip()
        if not query:
            return doi_result

        params: dict[str, str] = {
            "query.bibliographic": query,
            "query.title": query,
            "rows": str(_CROSSREF_ROWS),
        }

        # Add author disambiguation only when parsing is strong and citation
        # doesn't look editor-led (Ed./Eds.), where Crossref author filtering
        # can suppress the correct book-level record.
        author_query = _build_author_query(source.authors)
        if (
            author_query
            and source.parse_confidence >= HIGH_PARSE_CONFIDENCE_THRESHOLD
            and not _looks_like_editor_source(source.raw_text)
        ):
            params["query.author"] = author_query

        # Add container-title to separate editions published by different houses
        # under slightly different encyclopedia/journal titles.
        if source.journal and _is_specific_container_title(source.journal):
            params["query.container-title"] = source.journal

        # Year-range filter (±1 year) excludes papers from other editions whose
        # publication year differs from the cited one.  A tolerance of one year
        # absorbs common print-vs-online date discrepancies.
        if source.year:
            params["filter"] = (
                f"from-pub-date:{source.year - 1},until-pub-date:{source.year + 1}"
            )

        session = get_session()
        # Up to 3 high-yield variants (most constrained -> drop noisiest filter ->
        # bare title). Keeps anonymous 1 req/s pacing well within the per-DB timeout
        # under 3-way source concurrency instead of queuing 5+ requests per source.
        optional_keys = ("query.container-title", "query.author", "filter")
        present = [k for k in optional_keys if k in params]
        drops: list[tuple[str, ...]] = [()]
        if "query.container-title" in present:
            drops.append(("query.container-title",))
        elif "query.author" in present:
            drops.append(("query.author",))
        if present:
            drops.append(tuple(present))

        variants: list[dict[str, str]] = []
        for drop in drops:
            variant = {k: v for k, v in params.items() if k not in drop}
            if variant not in variants:
                variants.append(variant)

        # Stop early when we already have a strong match (saturated score, or
        # >= 0.85 with a matching title) so later variants don't waste rate-limit
        # slots or risk timing out. Once any match is found, transient errors or
        # remaining-budget timeouts on subsequent variants return `best` instead
        # of discarding it.
        best: MatchResult | None = doi_result
        for variant in variants:
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                if best is not None:
                    break
                raise asyncio.TimeoutError
            try:
                result = await asyncio.wait_for(
                    _fetch_best_match(session, variant, source),
                    timeout=remaining,
                )
            except (RateLimitedError, UpstreamError, aiohttp.ClientError, asyncio.TimeoutError):
                if best is not None:
                    break
                raise
            if result and (best is None or result.raw_score > best.raw_score):
                best = result
            if best and (
                best.score >= 1.0
                or (
                    best.score >= 0.85
                    and best.match_details.title_similarity >= TITLE_MATCH_THRESHOLD
                )
            ):
                break

        return best
    finally:
        _search_deadline.reset(deadline_token)


async def _fetch_best_match(
    session: aiohttp.ClientSession,
    params: dict[str, str],
    source: ParsedSource,
) -> MatchResult | None:
    """Execute one Crossref API request and return the highest-scoring match."""
    data = await _crossref_get_json(
        session, CROSSREF_API, params=params, pace=_crossref_pace_seconds()
    )
    if data is None:
        return None
    items = (data.get("message") or {}).get("items") or []
    return select_best_match(items, lambda item: _item_to_match(item, source), limit=_CROSSREF_ROWS)


def _collect_candidate_titles(item: dict[str, Any]) -> list[str]:
    """Collect all unique non-empty title variants from a Crossref work item.

    Includes ``title`` entries, ``original-title`` entries (for translated /
    multilingual works), and ``title + ": " + subtitle`` combinations when a
    ``subtitle`` is present and not already part of the base title.
    """
    titles: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        if not isinstance(value, str):
            return
        cleaned = value.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            titles.append(cleaned)

    raw_titles = item.get("title") or []
    base_titles: list[str] = []
    if isinstance(raw_titles, list):
        for t in raw_titles:
            _add(t)
            if isinstance(t, str) and t.strip():
                base_titles.append(t.strip())
    elif isinstance(raw_titles, str):
        _add(raw_titles)
        if raw_titles.strip():
            base_titles.append(raw_titles.strip())

    raw_orig = item.get("original-title") or []
    if isinstance(raw_orig, list):
        for t in raw_orig:
            _add(t)
    elif isinstance(raw_orig, str):
        _add(raw_orig)

    raw_subs = item.get("subtitle") or []
    subtitles = (
        [s.strip() for s in raw_subs if isinstance(s, str) and s.strip()]
        if isinstance(raw_subs, list)
        else ([raw_subs.strip()] if isinstance(raw_subs, str) and raw_subs.strip() else [])
    )
    if base_titles and subtitles:
        for base in base_titles:
            base_lower = base.lower()
            for sub in subtitles:
                if sub.lower() not in base_lower:
                    _add(f"{base}: {sub}")

    return titles or [""]


def _item_to_match(item: dict[str, Any], source: ParsedSource) -> MatchResult | None:
    """Convert a Crossref work item to a MatchResult, scoring all title variants."""
    candidate_titles = _collect_candidate_titles(item)

    authors = []
    for author in item.get("author") or []:
        if not isinstance(author, dict):
            continue
        family = (author.get("family") or "").strip()
        given = (author.get("given") or "").strip()
        if family or given:
            name = f"{family}, {given}".strip(", ")
        else:
            name = (author.get("name") or "").strip()
        if name:
            authors.append(name)

    # Year-extraction fallback chain: print → online → published → issued.
    # Crossref frequently emits ``{"date-parts": [[null]]}`` on published-print,
    # so only stop when the year element is actually a non-null integer.
    year: int | None = None
    for key in ("published-print", "published-online", "published", "issued"):
        date_parts = (item.get(key) or {}).get("date-parts") or []
        if date_parts and isinstance(date_parts[0], list) and date_parts[0]:
            raw_year = date_parts[0][0]
            if raw_year is not None and not isinstance(raw_year, bool):
                try:
                    year = int(raw_year)
                    break
                except (ValueError, TypeError):
                    pass

    doi = item.get("DOI") or ""

    journal_parts = item.get("container-title") or []
    journal = (journal_parts[0] or "") if isinstance(journal_parts, list) and journal_parts else ""

    editors: list[str] = []
    for ed in item.get("editor") or []:
        if not isinstance(ed, dict):
            continue
        family = (ed.get("family") or "").strip()
        given = (ed.get("given") or "").strip()
        name = f"{family}, {given}".strip(", ") if (family or given) else (ed.get("name") or "").strip()
        if name:
            editors.append(name)

    issn_list = [s for s in (item.get("ISSN") or []) if isinstance(s, str) and s]
    isbn_list = [s for s in (item.get("ISBN") or []) if isinstance(s, str) and s]

    base_candidate = {
        "database": "Crossref",
        "authors": authors,
        "year": year,
        "doi": doi,
        "journal": journal,
        "url": f"https://doi.org/{doi}" if doi else "",
        "search_url": build_search_url("Crossref", source.title or source.raw_text[:100]),
        "volume": item.get("volume") or None,
        "issue": item.get("issue") or None,
        "pages": item.get("page") or None,
        "publisher": item.get("publisher", "") or "",
        "editor": editors,
        "document_type": item.get("type", "") or "",
        "language": item.get("language", "") or "",
        "issn": issn_list,
        "isbn": isbn_list,
    }

    best: MatchResult | None = None
    for title in candidate_titles:
        match = score_match(source, {**base_candidate, "title": title})
        if match and (best is None or match.raw_score > best.raw_score):
            best = match
    return best


def _build_author_query(authors: list[str]) -> str:
    """Build a Crossref-friendly author query from parsed authors."""
    if not authors:
        return ""

    names: list[str] = []
    seen: set[str] = set()
    for author in authors:
        family = _extract_family_name(author)
        if not family:
            continue
        key = family.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(family)
        if len(names) >= 2:
            break

    return " ".join(names)


def _extract_family_name(author: str) -> str:
    """Extract a likely family name from an author token."""
    raw = (author or "").strip().strip(",.")
    if not raw:
        return ""
    if raw.lower() in {"ed", "eds", "editor", "editors"}:
        return ""

    if "," in raw:
        candidate = raw.split(",", 1)[0].strip()
    else:
        # Initials-first style: "A. Bajaj" -> "Bajaj"
        initials_first = re.match(r"^(?:[^\W\d_]\.?(?:\s+|$))+([^\W\d_][\w'\-]+)$", raw)
        if initials_first:
            candidate = initials_first.group(1).strip()
        else:
            parts = [p for p in re.split(r"\s+", raw) if p]
            candidate = parts[-1] if parts else ""

    # Keep letters from any script: the old ASCII-only filter turned
    # "Öztürk" into "ztrk" and "Şahin" into "ahin", which wrecked
    # query.author for Turkish citations.
    candidate = "".join(ch for ch in candidate if ch.isalpha() or ch in "-'").strip("-'")
    if len(candidate) < 2:
        return ""
    return candidate


def _looks_like_editor_source(raw_text: str) -> bool:
    """Detect book/editor citations where author filtering is unreliable."""
    text = (raw_text or "").lower()
    return bool(re.search(r"\b(?:ed\.|eds\.|editor|editors)\b", text))


def _is_specific_container_title(journal: str) -> bool:
    """Return False for short/generic container titles that over-filter results."""
    value = (journal or "").strip()
    if not value:
        return False

    normalized = "".join(ch for ch in value.lower() if ch.isalpha())
    if len(normalized) < 6:
        return False

    generic = {
        "proc",
        "proceedings",
        "conference",
        "conf",
        "journal",
        "book",
    }
    return normalized not in generic
