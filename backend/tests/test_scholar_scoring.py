"""Unit tests for POST /verify/score-scholar response metadata and strong-match early exit."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

_HERE = Path(__file__).resolve()
_BACKEND = _HERE.parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from api.verification import ScholarCandidate, ScoreScholarRequest, score_scholar
from models.source import ParsedSource
from models.verification_result import MatchDetails, MatchResult, VerificationResult
from services.job_store import verify_results


def _parsed_source() -> ParsedSource:
    return ParsedSource(
        raw_text="Smith, J. (2023). Deep Learning for Citation Checks. Journal of AI, 10(2), 1-10.",
        title="Deep Learning for Citation Checks",
        authors=["Smith, J."],
        year=2023,
        journal="Journal of AI",
        parse_confidence=0.95,
    )


def _seed_result(
    pdf_id: str,
    source_id: str,
    *,
    decision_tag: str = "fabricated",
    best_match: MatchResult | None = None,
    decision_tag_override: str | None = None,
) -> VerificationResult:
    res = VerificationResult(
        source_id=source_id,
        status="low" if best_match is None else "medium",
        decision_tag=decision_tag,  # type: ignore[arg-type]
        decision_tag_override=decision_tag_override,  # type: ignore[arg-type]
        best_match=best_match,
        all_results=[best_match] if best_match else [],
        databases_searched=["Crossref"],
    )
    verify_results[pdf_id] = {source_id: res}
    return res


def test_score_scholar_empty_candidates_reports_not_updated() -> None:
    pdf_id, source_id = "pdf-empty", "src-1"
    _seed_result(pdf_id, source_id, decision_tag="fabricated")
    try:
        with (
            patch("services.source_extractor.extract_source_fields", AsyncMock(return_value=_parsed_source())),
            patch("api.verification.merge_into_verify_cache", AsyncMock()),
            patch("api.verification.manager.broadcast", AsyncMock()),
        ):
            resp = asyncio.run(
                score_scholar(
                    ScoreScholarRequest(
                        pdf_id=pdf_id,
                        source_id=source_id,
                        source_text="Deep Learning for Citation Checks",
                        candidates=[],
                        full_source_text=_parsed_source().raw_text,
                    )
                )
            )
        assert resp["updated"] is False
        assert resp["best_match_changed"] is False
        assert resp["candidates_count"] == 0
        assert resp["decision_tag"] == "fabricated"
        assert resp["previous_decision_tag"] == "fabricated"
        assert "Google Scholar" in verify_results[pdf_id][source_id].databases_searched
    finally:
        verify_results.pop(pdf_id, None)


def test_score_scholar_upgrades_fabricated_to_valid_and_reports_transition() -> None:
    pdf_id, source_id = "pdf-valid", "src-2"
    _seed_result(pdf_id, source_id, decision_tag="fabricated")
    try:
        with (
            patch("services.source_extractor.extract_source_fields", AsyncMock(return_value=_parsed_source())),
            patch("api.verification.merge_into_verify_cache", AsyncMock()),
            patch("api.verification.manager.broadcast", AsyncMock()),
        ):
            resp = asyncio.run(
                score_scholar(
                    ScoreScholarRequest(
                        pdf_id=pdf_id,
                        source_id=source_id,
                        source_text="Deep Learning for Citation Checks",
                        candidates=[
                            ScholarCandidate(
                                title="Deep Learning for Citation Checks",
                                authors=["J Smith"],
                                year=2023,
                                journal="Journal of AI",
                                url="https://example.org/paper",
                            )
                        ],
                        full_source_text=_parsed_source().raw_text,
                    )
                )
            )
        assert resp["updated"] is True
        assert resp["best_match_changed"] is True
        assert resp["candidates_count"] == 1
        assert resp["previous_decision_tag"] == "fabricated"
        assert resp["decision_tag"] == "valid"
    finally:
        verify_results.pop(pdf_id, None)


def test_score_scholar_non_winning_candidate_keeps_updated_false() -> None:
    pdf_id, source_id = "pdf-lose", "src-3"
    strong_existing = MatchResult(
        database="Crossref",
        title="Deep Learning for Citation Checks",
        authors=["J. Smith"],
        year=2023,
        journal="Other Venue",
        score=0.92,
        raw_score=0.92,
        match_details=MatchDetails(title_similarity=1.0, author_match=1.0, year_match=1.0),
    )
    _seed_result(pdf_id, source_id, decision_tag="citation", best_match=strong_existing)
    try:
        with (
            patch("services.source_extractor.extract_source_fields", AsyncMock(return_value=_parsed_source())),
            patch("api.verification.merge_into_verify_cache", AsyncMock()),
            patch("api.verification.manager.broadcast", AsyncMock()),
        ):
            resp = asyncio.run(
                score_scholar(
                    ScoreScholarRequest(
                        pdf_id=pdf_id,
                        source_id=source_id,
                        source_text="Deep Learning for Citation Checks",
                        candidates=[
                            ScholarCandidate(
                                title="Completely Unrelated Paper",
                                authors=["Z. Nobody"],
                                year=1999,
                            )
                        ],
                        full_source_text=_parsed_source().raw_text,
                    )
                )
            )
        assert resp["updated"] is False
        assert resp["best_match_changed"] is False
        assert resp["candidates_count"] == 1
        assert resp["decision_tag"] == "citation"
        assert resp["previous_decision_tag"] == "citation"
    finally:
        verify_results.pop(pdf_id, None)


def test_score_scholar_strong_match_early_exit_short_circuits_remaining() -> None:
    pdf_id, source_id = "pdf-early", "src-4"
    _seed_result(pdf_id, source_id, decision_tag="fabricated")
    parsed = _parsed_source()
    score_calls = 0

    from services import match_scorer as real_scorer

    real_score_match = real_scorer.score_match

    def counting_score_match(src, cand):
        nonlocal score_calls
        score_calls += 1
        return real_score_match(src, cand)

    try:
        with (
            patch("services.source_extractor.extract_source_fields", AsyncMock(return_value=parsed)),
            patch("services.ner_extractor.extract_fields_ner", AsyncMock(return_value=parsed)),
            patch("services.match_scorer.score_match", side_effect=counting_score_match),
            patch("api.verification.merge_into_verify_cache", AsyncMock()),
            patch("api.verification.manager.broadcast", AsyncMock()),
        ):
            resp = asyncio.run(
                score_scholar(
                    ScoreScholarRequest(
                        pdf_id=pdf_id,
                        source_id=source_id,
                        source_text="Deep Learning for Citation Checks",
                        candidates=[
                            ScholarCandidate(title="Noise 1", authors=["A"], year=2020),
                            ScholarCandidate(title="Noise 2", authors=["B"], year=2021),
                            ScholarCandidate(
                                title="Deep Learning for Citation…",
                                authors=["J Smith"],
                                year=2023,
                                apa_citation=parsed.raw_text,
                            ),
                        ],
                        full_source_text=parsed.raw_text,
                    )
                )
            )
        assert resp["updated"] is True
        assert resp["decision_tag"] == "valid"
        # APA-enriched candidate was prioritized first and triggered early exit.
        assert score_calls == 1
    finally:
        verify_results.pop(pdf_id, None)
