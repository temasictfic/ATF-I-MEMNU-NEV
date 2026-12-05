"""TRDizin verifier - Turkish national academic database (JSON API)."""

from typing import Any
from urllib.parse import quote

from models.source import ParsedSource
from models.verification_result import MatchResult
from services.match_scorer import score_match

from verifiers._http import (
    acquire_or_rate_limited,
    build_headers,
    check_parked_url,
    check_rate_limit,
    get_session,
    raise_for_unexpected_status,
    read_json_dict,
)

TRDIZIN_API = "https://search.trdizin.gov.tr/api/defaultSearch/publication/"
_HOST = "search.trdizin.gov.tr"
_PACING_MAX_WAIT_SECONDS = 4.0


async def search(source: ParsedSource) -> MatchResult | None:
    """Search TRDizin by title via their JSON API."""
    query = (source.title or "").strip()
    if not query:
        return None

    params = {
        "q": query,
        "order": "relevance-DESC",
        "page": "1",
        "limit": "5",
    }

    search_url = f"https://search.trdizin.gov.tr/tr/yayin/ara?q={quote(query, safe=',')}&order=relevance-DESC&page=1&limit=20"

    session = get_session()
    check_parked_url(TRDIZIN_API)
    await acquire_or_rate_limited(_HOST, _PACING_MAX_WAIT_SECONDS)
    async with session.get(TRDIZIN_API, params=params, headers=build_headers()) as resp:
        check_rate_limit(resp)
        raise_for_unexpected_status(_HOST, resp)
        if resp.status != 200:
            return None
        data = await read_json_dict(_HOST, resp)

        hits = (data.get("hits") or {}).get("hits") or []
        if not hits:
            return None

        best: MatchResult | None = None
        for hit in hits[:5]:
            if not isinstance(hit, dict):
                continue
            match = _hit_to_match(hit, source, search_url)
            if match and (best is None or match.raw_score > best.raw_score):
                best = match
        return best


def _hit_to_match(hit: dict[str, Any], source: ParsedSource, search_url: str) -> MatchResult | None:
    """Convert a TRDizin API hit to a MatchResult."""
    src = hit.get("_source", {})
    if not src:
        return None

    # Collect all unique non-empty titles across abstracts so bilingual
    # Turkish/English records match whichever language the citation uses.
    titles: list[str] = []
    seen_titles: set[str] = set()
    for abstract in src.get("abstracts") or []:
        if not isinstance(abstract, dict):
            continue
        t = (abstract.get("title") or "").strip()
        if t and t not in seen_titles:
            seen_titles.add(t)
            titles.append(t)

    if not titles:
        return None

    # Authors
    authors = []
    for author in src.get("authors") or []:
        if not isinstance(author, dict):
            continue
        name = author.get("name") or ""
        if name:
            authors.append(name)

    # Year: coerced to int because score_match does arithmetic on it. A
    # string from the API ("2021") used to raise TypeError and surface as
    # an "error" result for the whole database.
    year = _coerce_year(src.get("publicationYear"))

    # DOI
    doi = src.get("doi") or ""

    # Journal
    journal = ""
    journal_info = src.get("journal") or {}
    if isinstance(journal_info, dict):
        journal = journal_info.get("name") or ""

    # URL: construct from the record ID
    record_id = hit.get("_id", "")
    url = f"https://search.trdizin.gov.tr/tr/yayin/detay/{record_id}" if record_id else ""
    if doi:
        url = f"https://doi.org/{doi}"

    # Pages: prefer "page" if present, otherwise build from start/end.
    raw_page = src.get("page")
    pages: str | None = str(raw_page).strip() if raw_page not in (None, "") else None
    if not pages:
        sp_raw = src.get("startPage")
        ep_raw = src.get("endPage")
        sp = str(sp_raw).strip() if sp_raw not in (None, "") else ""
        ep = str(ep_raw).strip() if ep_raw not in (None, "") else ""
        if sp and ep:
            pages = f"{sp}-{ep}"
        else:
            pages = sp or ep or None

    # Language tokens are short codes like "TUR" / "ENG"; normalise lowercase.
    lang_raw = src.get("lang") or src.get("language") or ""
    language = str(lang_raw).strip().lower() if lang_raw else ""

    # TRDizin nests bibliographic detail inside `issue` (an object, not a
    # string): {"number": "2", "volume": "6", "year": "2023", ...}. The
    # top-level `volume` field is always null — the real volume lives at
    # issue.volume. Pull both from the nested object; fall back to the
    # top-level keys only if the schema ever flattens them.
    raw_issue = src.get("issue")
    issue_obj = raw_issue if isinstance(raw_issue, dict) else {}
    volume_raw = issue_obj.get("volume") or src.get("volume")
    issue_raw = issue_obj.get("number") or (raw_issue if not isinstance(raw_issue, dict) else None)
    volume = str(volume_raw).strip() if volume_raw not in (None, "") else None
    issue = str(issue_raw).strip() if issue_raw not in (None, "") else None

    base_candidate = {
        "database": "TRDizin",
        "authors": authors,
        "year": year,
        "doi": doi,
        "journal": journal,
        "url": url,
        "search_url": search_url,
        "volume": volume,
        "issue": issue,
        "pages": pages,
        "language": language,
    }

    best: MatchResult | None = None
    for title in titles:
        match = score_match(source, {**base_candidate, "title": title})
        if match and (best is None or match.raw_score > best.raw_score):
            best = match
    return best


def _coerce_year(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        digits = value.strip()[:4]
        if digits.isdigit():
            return int(digits)
    return None
