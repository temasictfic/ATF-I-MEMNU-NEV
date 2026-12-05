"""Detect citation format (APA, MLA, Chicago, Harvard, Vancouver, IEEE) from source text.

Based on Kurallar.xlsx Sheet 2 "Atif Formatlari" distinguishing characteristics.
"""

import re
from enum import Enum


class CitationFormat(str, Enum):
    APA = "APA"
    MLA = "MLA"
    CHICAGO = "Chicago"
    HARVARD = "Harvard"
    VANCOUVER = "Vancouver"
    IEEE = "IEEE"


_UP = "A-ZÇĞİÖŞÜ"
_LO = "a-zçğıöşü"

_RE_YEAR_PARENS = re.compile(r"\.\s*\(\d{4}")
_RE_YEAR_NOPARENS = re.compile(rf"[.,]\s*\d{{4}}\.\s+[{_UP}]")
_RE_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_RE_QUOTED_TITLE = re.compile(r'["\u201C][^"\u201D]{10,}["\u201D]')
_RE_APA_INITIAL = re.compile(rf",\s*[{_UP}]\.")
_RE_VANCOUVER_START = re.compile(rf"^[{_UP}][{_LO}]+\s[{_UP}]{{1,3}}[,.]")
_RE_VANCOUVER_NO_DOT = re.compile(rf"\s[{_UP}]{{1,3}},\s")
_RE_DOT_INITIAL_COMMA = re.compile(rf"\s[{_UP}]\.\s*,")
_RE_IEEE_START = re.compile(rf"^[{_UP}]\.\s*[{_UP}]")
_RE_IEEE_MID = re.compile(rf",\s+[{_UP}]\.\s*[{_UP}]\.?\s+[{_UP}][{_LO}]")
_RE_FULL_NAME_START = re.compile(rf"^[{_UP}][{_LO}]{{2,}},\s+[{_UP}][{_LO}]{{2,}}")
_RE_QUOTE_COMMA_1 = re.compile(r'["\u201D],\s')
_RE_QUOTE_COMMA_2 = re.compile(r',\s*["\u201D]\s')
_RE_ET_AL = re.compile(r"et\s+al\.", re.IGNORECASE)
_RE_AND_WORD = re.compile(r"\band\b")
_RE_AMP = re.compile(r"\s&\s")
_RE_EARLY_YEAR = re.compile(rf"^[{_UP}].*?[.,]\s*\(?\d{{4}}\)?[.,]")
_RE_VOL = re.compile(r"\bvol\.\s*\d", re.IGNORECASE)


def detect_format(text: str) -> tuple[CitationFormat | None, float]:
    """Detect citation format from source text.

    Returns (format, confidence) where confidence is 0.0-1.0.
    Returns (None, 0.0) if no format can be determined.
    """
    if not text or len(text) < 20:
        return None, 0.0

    scores: dict[CitationFormat, float] = {fmt: 0.0 for fmt in CitationFormat}
    head150 = text[:150]
    head200 = text[:200]

    # --- Signal 1: Year in parentheses after period (APA/MLA/Chicago) ---
    if _RE_YEAR_PARENS.search(text):
        scores[CitationFormat.APA] += 2
        scores[CitationFormat.MLA] += 1
        scores[CitationFormat.CHICAGO] += 1

    # --- Signal 2: Year without parentheses after period (Harvard/Vancouver) ---
    if _RE_YEAR_NOPARENS.search(text):
        scores[CitationFormat.HARVARD] += 2
        scores[CitationFormat.VANCOUVER] += 2

    # --- Signal 3: Year near end of source (IEEE) ---
    # Only boost IEEE if year is near end AND not in parentheses (MLA/Chicago have (Year) near end too)
    year_matches = list(_RE_YEAR.finditer(text))
    if year_matches:
        last_year_pos = year_matches[-1].start()
        last_year_str = text[last_year_pos:last_year_pos + 4]
        last_year_in_parens = f"({last_year_str})" in text
        if last_year_pos / len(text) > 0.7:
            if not last_year_in_parens:
                scores[CitationFormat.IEEE] += 3
            else:
                # Year in parens near end = MLA or Chicago
                scores[CitationFormat.MLA] += 2
                scores[CitationFormat.CHICAGO] += 2

    # --- Signal 4: Title in double quotes (MLA/Chicago/IEEE) ---
    has_quotes = bool(_RE_QUOTED_TITLE.search(text))
    if has_quotes:
        scores[CitationFormat.MLA] += 2
        scores[CitationFormat.CHICAGO] += 2
        scores[CitationFormat.IEEE] += 2

    # --- Signal 5: Title NOT in quotes (APA/Harvard/Vancouver) ---
    if not has_quotes:
        scores[CitationFormat.APA] += 1
        scores[CitationFormat.HARVARD] += 1
        scores[CitationFormat.VANCOUVER] += 1

    # --- Signal 6: ", K." abbreviated initials with period (APA/Harvard) ---
    if _RE_APA_INITIAL.search(head150):
        scores[CitationFormat.APA] += 1
        scores[CitationFormat.HARVARD] += 1

    # --- Signal 7: No comma between last name and initial (Vancouver) ---
    # Vancouver: "Shingjergji K, Iren D" — LastName Initial(s) without comma/period between
    if _RE_VANCOUVER_START.search(text):
        scores[CitationFormat.VANCOUVER] += 3

    # --- Signal 8: No period after initial (Vancouver) ---
    # Vancouver initials have no period: "Liu G," not "Liu G.,"
    if _RE_VANCOUVER_NO_DOT.search(head150) and not _RE_DOT_INITIAL_COMMA.search(head150):
        scores[CitationFormat.VANCOUVER] += 2

    # --- Signal 9: Initials BEFORE last name (IEEE) ---
    # IEEE: "G. Liu" or "K. Y. Lee" at start or after comma
    # Must NOT match "Author, K." which is APA-style (initial AFTER last name)
    if _RE_IEEE_START.match(text) or _RE_IEEE_MID.search(head150):
        scores[CitationFormat.IEEE] += 3
    # Negative signal: full author names (not initials-first) = NOT IEEE
    has_full_name_start = bool(_RE_FULL_NAME_START.match(text))
    if has_full_name_start:
        scores[CitationFormat.IEEE] -= 2

    # --- Signal 10: Title ends with ," (IEEE) ---
    if _RE_QUOTE_COMMA_1.search(text) or _RE_QUOTE_COMMA_2.search(text):
        scores[CitationFormat.IEEE] += 2

    # --- Signal 11: "et al." usage (APA/MLA) ---
    has_et_al = bool(_RE_ET_AL.search(text))
    if has_et_al:
        scores[CitationFormat.APA] += 1
        scores[CitationFormat.MLA] += 1

    # --- Signal 12: "and" connector listing all authors (Chicago) ---
    # Chicago lists all authors with "and", no "et al."
    if _RE_AND_WORD.search(head200) and not has_et_al:
        scores[CitationFormat.CHICAGO] += 2
        # If full names + "and" + quotes: strong Chicago signal
        if has_quotes and has_full_name_start:
            scores[CitationFormat.CHICAGO] += 1

    # --- Signal 13: "&" connector (APA/Harvard) ---
    if _RE_AMP.search(head200):
        scores[CitationFormat.APA] += 1
        scores[CitationFormat.HARVARD] += 1

    # --- Signal 14: Year immediately after authors (position 2) ---
    # APA: "Author, K. (2025)." / Harvard: "Author, K., 2025."
    if _RE_EARLY_YEAR.search(head200):
        # Year appears early — check if it's position 2 (right after authors)
        if year_matches and year_matches[0].start() < len(text) * 0.35:
            scores[CitationFormat.APA] += 1
            scores[CitationFormat.HARVARD] += 1

    # --- Signal 15: "vol." or "pp." patterns (IEEE) ---
    if _RE_VOL.search(text):
        scores[CitationFormat.IEEE] += 1

    # Find the best and second-best scores
    sorted_formats = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    best_fmt, best_score = sorted_formats[0]
    second_score = sorted_formats[1][1] if len(sorted_formats) > 1 else 0

    # Minimum threshold
    if best_score < 3:
        return None, 0.0

    # Confidence: higher when the gap between best and second is large
    max_possible = 12.0  # approximate max achievable score
    base_confidence = min(best_score / max_possible, 1.0)

    # Reduce confidence if top two are close
    gap = best_score - second_score
    if gap <= 1:
        base_confidence *= 0.5
    elif gap <= 2:
        base_confidence *= 0.75

    return best_fmt, round(base_confidence, 2)
