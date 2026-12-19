"""Extract structured citation fields using the ONNX citation NER model.

Primary model: `hedwigai/citeparse-32m` (QUInt8 INT8 ONNX, 16 BIO labels:
AUTHOR, EDITOR, TITLE, CONTAINER, PUBLISHER, LOCATION, DATE, VOLUME, ISSUE,
PAGES, DOI, URL, ISBN, EDITION, IDENTIFIER, NOTE). Also remains backward-
compatible with legacy SIRIS-Lab/citation-parser-ENTITY labels.
"""

import asyncio
import logging
import re
from collections import defaultdict

from models.source import ParsedSource
from utils.doi_extractor import extract_arxiv_id, extract_doi
from utils.text_cleaning import split_authors_by_comma as _split_authors_by_comma
from utils.url_cleaner import clean_extracted_url, find_best_url

logger = logging.getLogger(__name__)

YEAR_RE = re.compile(r"\b((?:19|20)\d{2})(?=[a-z]?\b)", re.IGNORECASE)
_AUTHOR_GAP_RE = re.compile(
    r"^[\s,;&.·•\-]*(?:(?:and|ve)\b[\s,;&.·•\-]*)?$",
    re.IGNORECASE,
)
# Bridge consecutive TITLE or JOURNAL NER spans separated only by short
# punctuation/conjunction gaps (e.g. "Journal of Science" + " & " + "Engineering").
_TEXT_SPAN_GAP_RE = re.compile(
    r"^[\s,:;&.\-–—/]*(?:(?:and|ve|of|in|on|for|the|de|la|et)\b[\s,:;&.\-–—/]*)?$",
    re.IGNORECASE,
)


async def extract_fields_ner(raw_text: str) -> ParsedSource | None:
    """Extract structured fields from raw source text using SIRIS citation parser.

    Returns None if the pipeline is unavailable or extraction fails.
    """
    from services.ner_model_manager import get_pipeline

    pipeline = await get_pipeline()
    if pipeline is None:
        return None

    try:
        # Fast path: if NER spans are already cached (e.g. warmed during
        # exclusion prefixing), map them inline without a thread-pool hop.
        get_cached = getattr(pipeline, "get_cached", None)
        if callable(get_cached):
            cached_entities = get_cached(raw_text)
            if cached_entities is not None:
                return _extract_from_entities(cached_entities, raw_text)

        from services.ner_model_manager import get_inference_executor
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            get_inference_executor(), _extract, pipeline, raw_text
        )
    except Exception as e:  # noqa: BLE001
        # Exception messages from ONNX Runtime can contain non-UTF8 bytes
        # (Windows system error text in the local codepage). Use repr() +
        # type name to guarantee the log message is a safe ASCII/UTF8
        # Python string.
        logger.warning("NER extraction failed: %s: %s", type(e).__name__, repr(e))
        return None


def _extract(pipeline, raw_text: str) -> ParsedSource:
    """Run the NER pipeline and map results to ParsedSource.

    Synchronous — always call via ``run_in_executor`` from async code so
    the CPU/GPU forward pass does not block the event loop.
    """
    return _extract_from_entities(pipeline(raw_text), raw_text)


def _extract_from_entities(raw_entities: list[dict], raw_text: str) -> ParsedSource:
    """Map aggregated NER entity spans into a ``ParsedSource``."""
    # Group entities by label, using original text offsets
    by_label: dict[str, list[dict]] = defaultdict(list)
    for ent in raw_entities:
        label = ent["entity_group"]
        text = raw_text[ent["start"]:ent["end"]]
        by_label[label].append({
            "text": text,
            "score": ent["score"],
            "start": ent["start"],
            "end": ent["end"],
        })

    # --- Title --- (merge adjacent/bridgeable spans around punctuation like ':' or '&')
    title = _best_merged_text(raw_text, by_label.get("TITLE", []))
    if title:
        title = title.strip(" ,;:").strip("\"“”'‘’").rstrip(".")

    # --- Authors --- (citeparse uses AUTHOR; legacy SIRIS uses AUTHORS)
    authors = _parse_authors_from_raw(
        raw_text,
        by_label.get("AUTHOR", []) or by_label.get("AUTHORS", []),
    )

    # --- Year --- (citeparse uses DATE; legacy SIRIS uses PUBLICATION_YEAR)
    year = _parse_year(
        by_label.get("DATE", []) or by_label.get("PUBLICATION_YEAR", []) or by_label.get("YEAR", []),
        raw_text,
    )

    # --- Source (journal/conference/book container name) ---
    # citeparse uses CONTAINER; legacy SIRIS uses JOURNAL.
    source = _best_merged_text(
        raw_text,
        by_label.get("CONTAINER", []) or by_label.get("JOURNAL", []),
    )
    if source:
        source = source.strip(" ,;:.()[]")

    # --- Bibliographic extras (display-only, never feed into scoring).
    # Use _best_short_text for volume/issue so legitimate single-digit values
    # (e.g. "5(2)") are preserved rather than dropped.
    publisher = _best_text(by_label.get("PUBLISHER", []))
    volume = _best_short_text(by_label.get("VOLUME", []), min_score=0.4)
    issue = _best_short_text(by_label.get("ISSUE", []), min_score=0.4)
    pages = _parse_pages_combined(
        by_label.get("PAGES", []),
        by_label.get("PAGE_FIRST", []),
        by_label.get("PAGE_LAST", []),
    )
    issn = _collect_short_codes(by_label.get("ISSN", []), min_score=0.5, limit=2)
    isbn = _collect_short_codes(by_label.get("ISBN", []), min_score=0.4, limit=2)

    # --- DOI --- filter noise (lone periods, short fragments)
    doi = _parse_doi(by_label.get("DOI", []), raw_text)

    # --- arXiv ID --- from DOI entities or raw text
    arxiv_id = extract_arxiv_id(raw_text)

    # --- URL --- priority: doi > arxiv > first extracted URL
    url = _build_url(
        doi,
        arxiv_id,
        by_label.get("URL", []) or by_label.get("LINK_ONLINE_AVAILABILITY", []),
        raw_text,
    )

    # --- Confidence ---
    confidence = _compute_confidence(title, authors, year, doi, arxiv_id, source)

    return ParsedSource(
        raw_text=raw_text,
        title=title or "",
        authors=authors,
        year=year,
        url=url,
        journal=source,
        volume=volume,
        issue=issue,
        pages=pages,
        publisher=publisher,
        issn=issn,
        isbn=isbn,
        extraction_method="ner",
        parse_confidence=confidence,
    )


def _best_merged_text(
    raw_text: str,
    entities: list[dict],
    min_score: float = 0.3,
) -> str | None:
    """Merge adjacent/bridgeable NER spans and return the highest-scoring merged span.

    SIRIS occasionally splits a single TITLE or JOURNAL across punctuation or
    conjunctions (e.g. ``"Journal of Science"`` + ``" & "`` + ``"Engineering"``).
    Bridging spans separated only by ``_TEXT_SPAN_GAP_RE`` (and at most 16 chars)
    recovers the full field from ``raw_text`` offsets.
    """
    valid = [e for e in entities if e["score"] >= min_score and e["text"].strip()]
    if not valid:
        return None

    valid.sort(key=lambda e: e["start"])
    groups: list[dict] = []
    cur_start = valid[0]["start"]
    cur_end = valid[0]["end"]
    cur_weighted_score = valid[0]["score"] * max(1, cur_end - cur_start)
    cur_weight = max(1, cur_end - cur_start)

    for ent in valid[1:]:
        ent_weight = max(1, ent["end"] - ent["start"])
        if ent["start"] <= cur_end:
            cur_end = max(cur_end, ent["end"])
            cur_weighted_score += ent["score"] * ent_weight
            cur_weight += ent_weight
            continue
        gap = raw_text[cur_end:ent["start"]]
        if len(gap) <= 16 and _TEXT_SPAN_GAP_RE.match(gap):
            cur_end = max(cur_end, ent["end"])
            cur_weighted_score += ent["score"] * ent_weight
            cur_weight += ent_weight
        else:
            groups.append({
                "text": raw_text[cur_start:cur_end].strip(),
                "score": cur_weighted_score / cur_weight,
            })
            cur_start = ent["start"]
            cur_end = ent["end"]
            cur_weighted_score = ent["score"] * ent_weight
            cur_weight = ent_weight

    groups.append({
        "text": raw_text[cur_start:cur_end].strip(),
        "score": cur_weighted_score / cur_weight,
    })

    usable = [g for g in groups if len(g["text"]) > 1]
    if not usable:
        return None
    best = max(usable, key=lambda g: g["score"])
    return best["text"]


def _best_text(entities: list[dict], min_score: float = 0.3) -> str | None:
    """Pick the highest-scoring entity text, filtering low confidence."""
    valid = [e for e in entities if e["score"] >= min_score and len(e["text"].strip()) > 1]
    if not valid:
        return None
    best = max(valid, key=lambda e: e["score"])
    return best["text"].strip()


def _best_short_text(entities: list[dict], min_score: float) -> str | None:
    """Like ``_best_text`` but accepts single-character tokens — page numbers
    can legitimately be one digit."""
    valid = [e for e in entities if e["score"] >= min_score and e["text"].strip()]
    if not valid:
        return None
    best = max(valid, key=lambda e: e["score"])
    return best["text"].strip()


def _parse_pages_combined(
    pages_entities: list[dict],
    first_entities: list[dict],
    last_entities: list[dict],
) -> str | None:
    """Extract normalized page range from citeparse's ``PAGES`` span, falling
    back to legacy ``PAGE_FIRST`` + ``PAGE_LAST`` entities."""
    raw_pages = _best_short_text(pages_entities, min_score=0.4)
    if raw_pages:
        cleaned = re.sub(r"\s+", "", raw_pages.replace("–", "-").replace("—", "-")).strip(".,;:")
        if cleaned:
            return cleaned
    return _parse_pages(first_entities, last_entities)


def _parse_pages(first_entities: list[dict], last_entities: list[dict]) -> str | None:
    """Combine PAGE_FIRST + PAGE_LAST entities into ``"first-last"`` (or just
    ``"first"`` when last is missing)."""
    first = _best_short_text(first_entities, min_score=0.4)
    last = _best_short_text(last_entities, min_score=0.4)
    if first and last and first != last:
        return f"{first}-{last}"
    return first or last


def _collect_short_codes(entities: list[dict], min_score: float, limit: int) -> list[str]:
    """De-duped list of high-confidence ISSN/ISBN-style code strings."""
    seen: set[str] = set()
    out: list[str] = []
    for e in entities:
        if e["score"] < min_score:
            continue
        code = e["text"].strip()
        if code and code not in seen:
            seen.add(code)
            out.append(code)
            if len(out) >= limit:
                break
    return out


def _parse_authors_from_raw(raw_text: str, entities: list[dict]) -> list[str]:
    """Parse author entities into individual author names.

    Uses original raw_text offsets to reconstruct the full author span,
    since SIRIS may split AUTHORS into multiple entity chunks around
    separators like '&', 'and', 've'.
    """
    if not entities:
        return []

    valid = [e for e in entities if e["score"] >= 0.3]
    if not valid:
        return []

    # Reconstruct the primary author block from raw_text, bridging consecutive
    # AUTHORS spans only across pure author separators (',', ';', '&', 'and',
    # 've', whitespace). Stopping at the first non-separator gap prevents a
    # later AUTHORS entity (e.g. book editors) from pulling the year and title
    # into the author list.
    valid.sort(key=lambda e: e["start"])
    span_start = valid[0]["start"]
    span_end = valid[0]["end"]
    for ent in valid[1:]:
        if ent["start"] <= span_end:
            span_end = max(span_end, ent["end"])
            continue
        gap = raw_text[span_end:ent["start"]]
        if _AUTHOR_GAP_RE.match(gap):
            span_end = max(span_end, ent["end"])
        else:
            break
    full_text = raw_text[span_start:span_end].strip().rstrip(".(")

    if not full_text:
        return []

    # Normalize conjunctions to commas
    full_text = re.sub(r"\s*&\s*", ", ", full_text)
    full_text = re.sub(r"\s+and\s+", ", ", full_text, flags=re.IGNORECASE)
    full_text = re.sub(r"\s+ve\s+", ", ", full_text)  # Turkish "and"

    # Remove "et al." and Turkish equivalents ("vd.", "diğerleri")
    full_text = re.sub(
        r",?\s*(?:et\s+al|vd|diğerleri)\.?\s*$",
        "",
        full_text,
        flags=re.IGNORECASE,
    ).strip()

    # Try splitting by semicolons first (some formats)
    if ";" in full_text:
        parts = [p.strip() for p in full_text.split(";") if p.strip()]
    else:
        parts = _split_authors_by_comma(full_text)

    authors = []
    for part in parts:
        part = part.strip().rstrip(".,")
        if len(part) >= 2:
            authors.append(part)

    return authors[:20]


def _parse_year(entities: list[dict], raw_text: str) -> int | None:
    """Extract year from YEAR entities or fallback to regex.

    SIRIS occasionally splits a 4-digit year across adjacent subword
    entities (e.g. ``"2024"`` → ``"20"`` + ``"24"``); when the literal
    entity text fails the 4-digit regex, peek at the surrounding raw_text
    span to recover the full year. This also prevents page-range starts
    (``"1963"`` in ``"1963–1980"``) from winning over a fragmented
    publication year.
    """
    candidates: list[tuple[float, int, int]] = []  # (-score, start, year)
    for ent in entities:
        m = YEAR_RE.search(ent["text"])
        if m:
            val = int(m.group(1))
            if 1900 <= val <= 2099:
                candidates.append((-ent["score"], ent["start"], val))
                continue
        start = max(0, ent["start"] - 2)
        end = min(len(raw_text), ent["end"] + 2)
        m = YEAR_RE.search(raw_text[start:end])
        if m:
            val = int(m.group(1))
            if 1900 <= val <= 2099:
                candidates.append((-ent["score"], ent["start"], val))

    if candidates:
        candidates.sort()
        return candidates[0][2]

    m = YEAR_RE.search(raw_text)
    if m:
        val = int(m.group(1))
        if 1900 <= val <= 2099:
            return val
    return None


def _parse_doi(entities: list[dict], raw_text: str) -> str | None:
    """Extract DOI from DOI entities, filtering noise.

    Routes through `extract_doi`/`normalize_doi` so wrap-broken DOIs
    (`10.1038/s41598-023- 47595-7`) get rejoined instead of truncated.
    """
    for ent in sorted(entities, key=lambda e: -e["score"]):
        doi = extract_doi(ent.get("text") or "")
        if doi:
            return doi

    return extract_doi(raw_text)


def _build_url(doi: str | None, arxiv_id: str | None,
                link_entities: list[dict], raw_text: str) -> str | None:
    """Build the canonical URL: doi link > arxiv link > first extracted URL."""
    if doi:
        return f"https://doi.org/{doi}"
    if arxiv_id:
        return f"https://arxiv.org/abs/{arxiv_id}"

    # Fall back to first URL from entities or regex. NER spans frequently
    # contain a literal space from a PDF line wrap, so route through the
    # cleaner. NER also sometimes truncates the span at a domain boundary
    # (`https://openaccess.thecvf` instead of the full path), so we always
    # also extract from raw text and prefer whichever is longer when one is
    # a prefix of the other.
    raw_url = find_best_url(raw_text)
    for ent in link_entities:
        cleaned = clean_extracted_url(ent.get("text"))
        if not cleaned:
            continue
        if raw_url and raw_url.startswith(cleaned) and len(raw_url) > len(cleaned):
            return raw_url
        return cleaned

    return raw_url


def _compute_confidence(
    title: str | None,
    authors: list[str],
    year: int | None,
    doi: str | None,
    arxiv_id: str | None,
    source: str | None,
) -> float:
    """Compute parse confidence from extracted fields."""
    score = 0.0

    if doi or arxiv_id:
        score += 0.40
    if authors:
        score += 0.20
    if year and 1900 <= year <= 2099:
        score += 0.15
    if title and len(title) >= 10:
        score += 0.15
    if source and len(source) >= 3:
        score += 0.10

    return min(round(score, 2), 1.0)
