"""Regression tests for verification decision classification.

Run with: `python backend/tests/test_decision_classification.py`
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
_BACKEND = _HERE.parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from models.source import ParsedSource
from models.verification_result import MatchDetails, MatchResult
from services.match_scorer import (
    TITLE_MATCH_THRESHOLD,
    classify_decision,
    determine_verification_status,
)


def _source(year: int | None) -> ParsedSource:
    return ParsedSource(
        raw_text="Ada Lovelace. Computing Notes.",
        title="Computing Notes",
        authors=["Lovelace, Ada"],
        year=year,
        journal="Analytical Journal",
    )


def _match(year: int | None) -> MatchResult:
    return MatchResult(
        database="Test database",
        title="Computing Notes",
        authors=["Ada Lovelace"],
        year=year,
        journal="Analytical Journal",
        score=1.0,
        raw_score=1.0,
        match_details=MatchDetails(title_similarity=TITLE_MATCH_THRESHOLD),
    )


def test_year_variations_do_not_change_a_valid_decision() -> None:
    for source_year, match_year in (
        (2024, 2024),  # matching years
        (2024, 2020),  # mismatching years
        (2024, None),  # candidate year missing
        (None, 2024),  # source year missing
        (None, None),  # both years missing
    ):
        assert classify_decision(_source(source_year), _match(match_year)) == "valid"


def test_year_only_mismatch_remains_visible_as_a_problem_chip() -> None:
    source = _source(2024)
    match = _match(2020)

    assert classify_decision(source, match) == "valid"
    _, problem_tags = determine_verification_status(source, match)
    assert problem_tags == ["!year"]


def test_title_normalization_folds_turkish_diacritics_and_punctuation() -> None:
    from services.match_scorer import score_match

    src = ParsedSource(
        raw_text="Yılmaz, A. (2022). İSTANBUL İKLİM DEĞİŞİKLİĞİ: BİR İNCELEME. Dergi.",
        title="İSTANBUL İKLİM DEĞİŞİKLİĞİ: BİR İNCELEME.",
        authors=["Yılmaz, A."],
        year=2022,
        journal="Dergi",
    )
    cand = {
        "database": "Crossref",
        "title": "Istanbul iklim degisikligi — bir inceleme",
        "authors": ["Yilmaz, A."],
        "year": 2022,
        "journal": "Dergi",
    }
    m = score_match(src, cand)
    assert m.match_details.title_similarity == 1.0
    assert classify_decision(src, m) == "valid"


def test_venue_leading_prefix_does_not_strip_in_from_words() -> None:
    from services.match_scorer import (
        _canonicalise_venue,
        _venue_similarity_score,
        _venues_match,
    )

    src_journal = "International Journal for the Psychology of Religion"
    cand_journal = "The International Journal for the Psychology of Religion"

    assert _canonicalise_venue(src_journal) == "international journal for the psychology of religion"
    assert _canonicalise_venue(cand_journal) == "international journal for the psychology of religion"
    assert _venue_similarity_score(src_journal, cand_journal) == 1.0
    assert _venues_match(src_journal, cand_journal)

    # Other words starting with "In" or "In-" must remain intact
    assert _canonicalise_venue("Information Sciences") == "information sciences"
    assert _canonicalise_venue("In-Situ Materials") == "in-situ materials"

    # Real leading framings are still stripped completely
    assert _canonicalise_venue("In: Handbook of Psychology") == "handbook of psychology"
    assert _canonicalise_venue("In Proceedings of the ACM Conference") == "acm conference"
    assert _canonicalise_venue("In: Proceedings of the IEEE") == "ieee"
    assert _canonicalise_venue("Proc. of the IEEE") == "ieee"
    assert _canonicalise_venue("The Lancet") == "lancet"

    # End-to-end chip check for the Abu-Raiya reference
    src = ParsedSource(
        raw_text=(
            "Abu-Raiya, H.; Pargament, K. I.; Mahoney, A.; Stein, C.(2008)."
            "A psychological measure of Islamic religiousness: Development and initial validation."
            "International Journal for the Psychology of Religion."
        ),
        title="A psychological measure of Islamic religiousness: Development and initial validation",
        authors=["Abu-Raiya, H.", "Pargament, K. I.", "Mahoney, A.", "Stein, C."],
        year=2008,
        journal=src_journal,
    )
    match = MatchResult(
        database="Crossref",
        title="A Psychological Measure of Islamic Religiousness: Development and Evidence for Reliability and Validity",
        authors=[
            "Abu Raiya, Hisham",
            "Pargament, Kenneth I.",
            "Mahoney, Annette",
            "Stein, Catherine",
        ],
        year=2008,
        journal=cand_journal,
        score=0.96,
        raw_score=0.96,
        match_details=MatchDetails(title_similarity=0.813),
    )
    _, problem_tags = determine_verification_status(src, match)
    assert "!journal" not in problem_tags


if __name__ == "__main__":
    test_year_variations_do_not_change_a_valid_decision()
    test_year_only_mismatch_remains_visible_as_a_problem_chip()
    test_title_normalization_folds_turkish_diacritics_and_punctuation()
    test_venue_leading_prefix_does_not_strip_in_from_words()
    print("All decision classification tests passed.")
