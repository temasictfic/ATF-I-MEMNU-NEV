"""PubMed (NCBI E-utilities) verifier - US National Library of Medicine.

PubMed covers 36M+ biomedical citations. While it overlaps with Europe PMC,
PubMed has unique US-focused content and earlier indexing of some records.
No API key required, but an api_key (NCBI) improves rate limits from 3/s
to 10/s. Per NCBI's E-utilities Usage Policy, every request must also
identify the caller via ``tool=`` and ``email=`` parameters — failure to
do so can result in the IP being blocked.
https://www.ncbi.nlm.nih.gov/books/NBK25497/
"""

from urllib.parse import quote

import aiohttp
from models.source import ParsedSource
from models.verification_result import MatchResult
from scrapers.rate_limiter import rate_limiter
from services.match_scorer import score_match
from services.scoring_constants import DOI_MATCH_MIN_SCORE
from services.search_settings import get_polite_pool_email

from verifiers._http import (
    UnauthorizedError,
    build_headers,
    check_parked_url,
    check_rate_limit,
    check_unauthorized_cooldown,
    get_session,
    raise_for_unexpected_status,
    read_json_dict,
    record_unauthorized_cooldown,
    strip_phrase_chars,
    strip_pubmed_field_chars,
)

_NCBI_TOOL = "AtfiMemnu"

ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
_HOST = "eutils.ncbi.nlm.nih.gov"

# Cooldown after NCBI rejects the supplied key — avoids hammering eutils
# with denied requests for every reference in a batch.
_UNAUTHORIZED_COOLDOWN_SEC = 3600.0
_UNAUTHORIZED_HINT = (
    "NCBI rejected the API key. Update it in Settings → API Keys "
    "(generate one at https://www.ncbi.nlm.nih.gov/account/settings/)."
)


def _pubmed_pace_seconds(api_key: str | None) -> float | None:
    """Per-request pacing override matching NCBI's tier ceilings.

    Anonymous: 3 req/s — return ``None`` to defer to the limiter's host
    default (currently 0.4 s ≈ 2.5 req/s, conservative for the 3/s cap).
    Keyed: 10 req/s — return 0.105 s pace (≈ 9.5 req/s) to leave a small
    headroom for clock drift before tripping a 429.
    """
    if api_key:
        return 0.105
    return None


async def search(source: ParsedSource, api_key: str | None = None) -> MatchResult | None:
    """Search PubMed by DOI or title.

    Errors propagate so the orchestrator can surface them as
    ``db_status: "error"`` instead of silently returning ``not_found``.
    """
    session = get_session()
    # Priority 1: DOI lookup (quoted and sanitized for Entrez field syntax)
    doi_result: MatchResult | None = None
    if source.doi:
        safe_doi = strip_phrase_chars(strip_pubmed_field_chars(source.doi))
        if safe_doi:
            doi_result = await _search_query(session, f'"{safe_doi}"[doi]', source, api_key)
            if doi_result and doi_result.score >= DOI_MATCH_MIN_SCORE:
                return doi_result

    # Priority 2: Title search. Strip ``[`` ``]`` ``"`` ``\`` so brackets or
    # quotes in the title cannot break Entrez query parsing. Try an exact
    # scoped phrase first, then fall back to an unquoted title query in case
    # of minor OCR punctuation/word differences.
    query = strip_phrase_chars(strip_pubmed_field_chars(source.title or ""))
    if not query:
        return doi_result

    title_result = await _search_query(session, f'"{query}"[Title]', source, api_key)
    if title_result is None:
        title_result = await _search_query(session, f'{query}[Title]', source, api_key)
    if title_result and (doi_result is None or title_result.raw_score > doi_result.raw_score):
        return title_result
    return doi_result


async def _search_query(
    session: aiohttp.ClientSession,
    query: str,
    source: ParsedSource,
    api_key: str | None = None,
) -> MatchResult | None:
    """Execute an ESearch + ESummary and return the best match."""
    has_key = bool(api_key)
    if has_key:
        check_unauthorized_cooldown(_HOST, api_key, _UNAUTHORIZED_HINT)

    # Per NCBI policy, every request includes ``tool`` (app id) and
    # ``email`` (contact). Without them, NCBI may block the IP after the
    # first usage spike — they treat unidentified traffic as suspicious.
    base_identification: dict[str, str] = {"tool": _NCBI_TOOL}
    polite_email = get_polite_pool_email()
    if polite_email:
        base_identification["email"] = polite_email

    params: dict[str, str] = {
        **base_identification,
        "db": "pubmed",
        "term": query,
        "retmode": "json",
        "retmax": "5",
    }
    if api_key:
        params["api_key"] = api_key

    # Step 1: ESearch to get PMIDs
    check_parked_url(ESEARCH_URL)
    await rate_limiter.acquire(_HOST, rate=_pubmed_pace_seconds(api_key))
    check_parked_url(ESEARCH_URL)
    async with session.get(ESEARCH_URL, params=params, headers=build_headers()) as resp:
        check_rate_limit(resp)
        if has_key and resp.status in (401, 403):
            record_unauthorized_cooldown(_HOST, api_key, _UNAUTHORIZED_COOLDOWN_SEC)
            raise UnauthorizedError(_HOST, detail=_UNAUTHORIZED_HINT, status=resp.status)
        raise_for_unexpected_status(_HOST, resp)
        if resp.status != 200:
            return None
        data = await read_json_dict(_HOST, resp)
        id_list = (data.get("esearchresult") or {}).get("idlist") or []
        if not id_list:
            return None

    # Step 2: ESummary to get metadata
    summary_params: dict[str, str] = {
        **base_identification,
        "db": "pubmed",
        "id": ",".join(id_list),
        "retmode": "json",
    }
    if api_key:
        summary_params["api_key"] = api_key

    check_parked_url(ESUMMARY_URL)
    await rate_limiter.acquire(_HOST, rate=_pubmed_pace_seconds(api_key))
    check_parked_url(ESUMMARY_URL)
    async with session.get(ESUMMARY_URL, params=summary_params, headers=build_headers()) as resp:
        check_rate_limit(resp)
        if has_key and resp.status in (401, 403):
            record_unauthorized_cooldown(_HOST, api_key, _UNAUTHORIZED_COOLDOWN_SEC)
            raise UnauthorizedError(_HOST, detail=_UNAUTHORIZED_HINT, status=resp.status)
        raise_for_unexpected_status(_HOST, resp)
        if resp.status != 200:
            return None
        data = await read_json_dict(_HOST, resp)
        results = data.get("result") or {}
        if not isinstance(results, dict):
            return None

        best: MatchResult | None = None
        for pmid in id_list:
            item = results.get(pmid)
            if not isinstance(item, dict):
                continue
            match = _item_to_match(item, pmid, source)
            if match and (best is None or match.raw_score > best.raw_score):
                best = match
        return best


def _item_to_match(item: dict, pmid: str, source: ParsedSource) -> MatchResult | None:
    title = item.get("title") or ""

    # Authors come as list of dicts with "name" key
    author_list = item.get("authors") or []
    authors = [a.get("name", "") for a in author_list if isinstance(a, dict) and a.get("name")]

    year = None
    pub_date = item.get("pubdate") or ""
    if pub_date:
        try:
            year = int(str(pub_date)[:4])
        except (ValueError, TypeError):
            pass

    doi = ""
    article_ids = item.get("articleids") or []
    for aid in article_ids:
        if isinstance(aid, dict) and aid.get("idtype") == "doi":
            doi = aid.get("value") or ""
            break

    journal = item.get("fulljournalname") or item.get("source") or ""
    url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"

    issn_list = [
        v for v in (item.get("issn", ""), item.get("essn", ""))
        if isinstance(v, str) and v
    ]
    pubtypes = item.get("pubtype") or []
    document_type = ""
    if isinstance(pubtypes, list) and pubtypes:
        document_type = str(pubtypes[0]) if pubtypes[0] else ""

    search_query = source.title or source.raw_text[:100]
    candidate = {
        "database": "PubMed",
        "title": title,
        "authors": authors,
        "year": year,
        "doi": doi,
        "journal": journal,
        "url": url,
        "search_url": f"https://pubmed.ncbi.nlm.nih.gov/?term={quote(search_query)}",
        "volume": item.get("volume") or None,
        "issue": item.get("issue") or None,
        "pages": item.get("pages") or None,
        "document_type": document_type,
        "issn": issn_list,
    }

    return score_match(source, candidate)
