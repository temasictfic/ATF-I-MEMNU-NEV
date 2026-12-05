"""Text cleaning utilities for source processing."""

import re

# Matches exactly the source-number prefixes used by source detection.
REF_NUMBER_PREFIX_PATTERNS = [
    re.compile(r"^\s*\[(\d{1,3})\]\s*"),   # [1] Text...
    re.compile(r"^\s*(\d{1,3})\.\s+"),     # 1. Text...
    re.compile(r"^\s*(\d{1,3})\)\s+"),     # 1) Text...
    re.compile(r"^\s*(\d{1,3})-\s*"),      # 1- Text...
]

# Access-date footers/noise frequently seen in sources.
ACCESS_DATE_PATTERNS = [
    r"(?i)[,;]?\s*son\s+eri[şs]im\s+tarihi\s*:?\s*\d{1,2}\s+[A-Za-zÇĞİÖŞÜçğıöşü]+\s+\d{4}\.?",
    r"(?i)[,;]?\s*eri[şs]im\s+tarihi\s*:?\s*\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\.?",
]

# Four-digit publication years 1900–2099.
YEAR_PATTERN = re.compile(r"\b((?:19|20)\d{2})\b")

# Author conjunctions ("&", "and", "ve") substituted by ", " in author lists.
# Order is significant: ampersand first, then English "and" (case-insensitive),
# then Turkish "ve". Keep this contract — call sites that previously inlined
# these substitutions relied on this ordering.
_CONJUNCTION_AMP = re.compile(r"\s+&\s+")
_CONJUNCTION_AND = re.compile(r"\s+and\s+", re.IGNORECASE)
_CONJUNCTION_VE = re.compile(r"\s+ve\s+")


def is_valid_year(val: int) -> bool:
    """True if `val` is a plausible publication year (1900–2099)."""
    return 1900 <= val <= 2099


def normalize_author_conjunctions(text: str) -> str:
    """Replace " & ", " and ", " ve " separators with ", " in an author list."""
    text = _CONJUNCTION_AMP.sub(", ", text)
    text = _CONJUNCTION_AND.sub(", ", text)
    text = _CONJUNCTION_VE.sub(", ", text)
    return text


def strip_source_noise(text: str) -> str:
    """Remove leading source numbering and access-date fragments."""
    cleaned = text or ""

    for pattern in REF_NUMBER_PREFIX_PATTERNS:
        next_cleaned = pattern.sub("", cleaned, count=1)
        if next_cleaned != cleaned:
            cleaned = next_cleaned
            break

    for pattern in ACCESS_DATE_PATTERNS:
        cleaned = re.sub(pattern, " ", cleaned)

    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


# Exact uppercase and lowercase Latin-Extended classes (0x00C0..0x024F) so
# uppercase Turkish/accented capitals (Ö, Ş, Ç, İ, Ü, À-Ö) are never treated
# as lowercase letters inside author-splitting patterns.
_UPPER_CLS = "A-Z" + "".join(chr(c) for c in range(0x00C0, 0x0250) if chr(c).isupper())
_LOWER_CLS = "a-z" + "".join(chr(c) for c in range(0x00C0, 0x0250) if chr(c).islower())

# Complete "Surname Initial(s)" Vancouver entry or leading-initial IEEE entry ("G. Liu").
_COMPLETE_VANC_RE = re.compile(
    rf"^[{_UPPER_CLS}][{_LOWER_CLS}]+(?:[-\s][{_UPPER_CLS}][{_LOWER_CLS}]+)*"
    rf"\s+[{_UPPER_CLS}](?:\.?[{_UPPER_CLS}]){{0,3}}\.?$"
)
_IEEE_LEADING_RE = re.compile(rf"^[{_UPPER_CLS}]\.\s+")
_FIRST_LAST_RE = re.compile(
    rf"^[{_UPPER_CLS}][{_LOWER_CLS}]+(?:\s+[{_UPPER_CLS}][{_LOWER_CLS}]+)+$"
)
# Initials: plain ("A.", "A. S."), hyphenated ("R.-N."), compound ("A.-r."), Brazilian ("C. d. S.").
_INITIALS_RE = re.compile(
    rf"^[{_UPPER_CLS}](?:[.\-\s]+(?:[{_UPPER_CLS}]|[{_LOWER_CLS}]+))*\.?$"
)
# Given-name section: plain ("John"), hyphenated ("Ying-Chun"), first + middle ("Julian P.", "Buse Nur").
_FIRST_NAME_RE = re.compile(
    rf"^[{_UPPER_CLS}][{_LOWER_CLS}]*(?:-[{_UPPER_CLS}{_LOWER_CLS}]+)?"
    rf"(?:\s+[{_UPPER_CLS}][{_LOWER_CLS}]*(?:-[{_UPPER_CLS}{_LOWER_CLS}]+)?)?\.?$"
)


def split_authors_by_comma(text: str) -> list[str]:
    """Split a comma-separated author string, keeping 'Last, Init.' and 'Last, First' pairs together."""
    parts = [p.strip() for p in text.split(",") if p.strip()]
    authors: list[str] = []
    i = 0
    while i < len(parts):
        part = parts[i]
        if _COMPLETE_VANC_RE.match(part) or _IEEE_LEADING_RE.match(part):
            authors.append(part)
            i += 1
            continue
        if i + 1 < len(parts):
            next_part = parts[i + 1].strip()
            if _FIRST_LAST_RE.match(part) and _FIRST_LAST_RE.match(next_part):
                authors.append(part)
                i += 1
                continue
            if _INITIALS_RE.match(next_part) or _FIRST_NAME_RE.match(next_part):
                authors.append(f"{part}, {next_part}")
                i += 2
                continue
        if len(part) > 1:
            authors.append(part)
        i += 1
    return authors
