"""Canonical label schema, normalization, and validation for citation exclusion classification."""

from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    from backend.utils.text_cleaning import normalize_citation_spacing, strip_source_noise
except ModuleNotFoundError:
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from backend.utils.text_cleaning import normalize_citation_spacing, strip_source_noise

# Canonical 8-class reference-type taxonomy.
# Class 0 is verifiable peer-reviewed journal articles; classes 1..7 are
# excludable ("Muaf") categories individually toggleable in Settings.
LABELS: tuple[str, ...] = (
    "journal_article",
    "proceedings_article",
    "book",
    "dataset",
    "thesis",
    "patent",
    "preprint",
    "report_other",
)

LABEL2ID: dict[str, int] = {label: idx for idx, label in enumerate(LABELS)}
ID2LABEL: dict[int, str] = {idx: label for idx, label in enumerate(LABELS)}

EXCLUDABLE_LABELS: frozenset[str] = frozenset(LABELS[1:])

LABEL_DISPLAY_TR: dict[str, str] = {
    "journal_article": "Dergi Makalesi",
    "proceedings_article": "Bildiri",
    "book": "Kitap / Kitap Bölümü",
    "dataset": "Veri Seti",
    "thesis": "Tez",
    "patent": "Patent",
    "preprint": "Ön Baskı",
    "report_other": "Kurum / Rapor / Diğer",
}

LABEL_DISPLAY_EN: dict[str, str] = {
    "journal_article": "Journal Article",
    "proceedings_article": "Conference Proceeding",
    "book": "Book / Chapter",
    "dataset": "Dataset",
    "thesis": "Thesis / Dissertation",
    "patent": "Patent",
    "preprint": "Preprint",
    "report_other": "Report / Standard / Other",
}

BASE_MODEL_ID = "hotchpotch/bekko-embedding-v1-a25m"
MAX_SEQ_LENGTH = 256
DEFAULT_CONFIDENCE_THRESHOLD = 0.70

_WHITESPACE_RE = re.compile(r"\s+")


def clean_citation_text(text: str, *, already_stripped: bool = False) -> str:
    """Normalize raw citation text identically at training and inference time."""
    cleaned = text if already_stripped else strip_source_noise(text)
    cleaned = normalize_citation_spacing(cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def validate_record(record: dict, line_no: int = 0) -> list[str]:
    """Validate a single JSONL record for the exclusion classification dataset."""
    errors: list[str] = []
    prefix = f"line {line_no}" if line_no else "record"

    text = record.get("text")
    if not isinstance(text, str) or len(text.strip()) < 10:
        errors.append(f"{prefix}: missing or too-short 'text'")

    label = record.get("label")
    if label not in LABEL2ID:
        errors.append(f"{prefix}: invalid label {label!r} (expected one of {LABELS})")

    source = record.get("source")
    if not isinstance(source, str) or not source.strip():
        errors.append(f"{prefix}: missing 'source'")

    return errors
