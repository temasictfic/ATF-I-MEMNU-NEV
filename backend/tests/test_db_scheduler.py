"""Tests for dynamic database ordering, pre-flight filtering, staging, and rotation."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

_BACKEND = Path(__file__).resolve().parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

os.environ.setdefault("ATFI_OUTPUT_DIR", tempfile.mkdtemp(prefix="atfi-test-"))
os.environ.setdefault("ATFI_NER_ENABLED", "false")

from models.settings import AppSettings, DatabaseConfig  # noqa: E402
from models.source import ParsedSource  # noqa: E402
from models.verification_result import MatchDetails, MatchResult  # noqa: E402
from scrapers.rate_limiter import RateLimiter  # noqa: E402
from services import db_scheduler as sched  # noqa: E402
from services import settings_store  # noqa: E402
from services import verification_orchestrator as orch  # noqa: E402


def _all_enabled_configs() -> dict[str, DatabaseConfig]:
    return {
        db.id: db.model_copy(update={"enabled": True})
        for db in AppSettings.default().databases
    }


def _dummy_registry() -> dict[str, tuple[str, Any]]:
    async def noop(parsed, **kwargs):
        return None

    return {
        db.id: (db.name, noop)
        for db in AppSettings.default().databases
    }


def _ids(stages: list[list[sched.VerifierEntry]]) -> list[list[str]]:
    return [[e[0] for e in stage] for stage in stages]


# --- Rate limiter explicit defaults -----------------------------------------


def test_rate_limiter_has_explicit_base_and_wos_rates() -> None:
    limiter = RateLimiter()
    assert limiter.rate_for("api.base-search.net") == 1.0
    assert limiter.rate_for("api.clarivate.com") == 1.0


# --- Pre-flight filtering ---------------------------------------------------


def test_partition_skips_keyless_wos_base_and_idless_arxiv() -> None:
    parsed = ParsedSource(
        raw_text="Smith, J. (2021). Regular Journal Paper. Nature.",
        title="Regular Journal Paper",
        year=2021,
    )
    active, skipped = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys={}
    )
    active_ids = {e[0] for e in active}
    skipped_ids = {e[0] for e in skipped}
    assert skipped_ids == {"wos", "base", "arxiv"}
    assert "wos" not in active_ids
    assert "base" not in active_ids
    assert "arxiv" not in active_ids


def test_partition_includes_arxiv_and_keyed_wos_base_when_eligible() -> None:
    parsed = ParsedSource(
        raw_text="Doe, J. (2022). Attention is neat. https://arxiv.org/abs/2201.00001",
        title="Attention is neat",
        url="https://arxiv.org/abs/2201.00001",
        year=2022,
    )
    active, skipped = sched.partition_verifiers(
        _all_enabled_configs(),
        _dummy_registry(),
        parsed,
        api_keys={"wos": "k1", "base": "k2"},
    )
    active_ids = {e[0] for e in active}
    assert skipped == []
    assert {"wos", "base", "arxiv"} <= active_ids


# --- Dynamic key-aware ordering & 2-stage Strong Match plans ----------------


def test_strong_match_keyless_protects_openalex_openaire_and_s2_in_stage2() -> None:
    parsed = ParsedSource(
        raw_text="Author, A. (2020). Some Paper. Journal.",
        title="Some Paper",
        year=2020,
    )
    active, _ = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys={}
    )
    stages = sched.build_execution_plan(
        active,
        parsed,
        api_keys={},
        polite_email=None,
        strong_match_enabled=True,
        auto_order=True,
        source_index=1,  # rotation must NOT apply when Strong Match is ON
        concurrency=3,
        max_concurrent_apis=5,
    )
    assert _ids(stages) == [
        ["crossref"],
        ["openalex", "openaire", "semantic_scholar", "europe_pmc", "trdizin", "open_library", "pubmed"],
    ]


def test_strong_match_keyed_openalex_leads_stage2_ahead_of_other_keyed_dbs() -> None:
    parsed = ParsedSource(
        raw_text="Author, A. (2020). Paper. https://doi.org/10.1000/xyz",
        title="Paper",
        url="https://doi.org/10.1000/xyz",
        year=2020,
    )
    keys = {"openalex": "oa-key", "semantic_scholar": "s2-key", "base": "base-key"}
    active, _ = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys=keys
    )
    stages = sched.build_execution_plan(
        active,
        parsed,
        api_keys=keys,
        polite_email=None,
        strong_match_enabled=True,
        auto_order=True,
        source_index=0,
        concurrency=3,
        max_concurrent_apis=5,
    )
    assert _ids(stages)[0] == ["crossref"]
    assert _ids(stages)[1][:3] == ["openalex", "base", "semantic_scholar"]


def test_strong_match_all_keys_institutional_places_top_core_in_stage1_and_demotes_europe_pmc() -> None:
    parsed = ParsedSource(
        raw_text="Author, A. (2021). Paper. Journal.",
        title="Paper",
        year=2021,
    )
    keys = {
        "openalex": "oa-key",
        "openaire": "oa-refresh",
        "wos": "wos-key",
        "wos_tier": "starter_institutional",
        "semantic_scholar": "s2-key",
        "base": "base-key",
    }
    active, _ = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys=keys
    )
    stages = sched.build_execution_plan(
        active,
        parsed,
        api_keys=keys,
        polite_email="user@example.edu",
        strong_match_enabled=True,
        auto_order=True,
        source_index=2,
        concurrency=3,
        max_concurrent_apis=5,
    )
    assert _ids(stages) == [
        ["crossref", "openaire", "wos"],
        ["openalex", "semantic_scholar", "base", "trdizin", "open_library", "europe_pmc", "pubmed"],
    ]


def test_strong_match_wos_free_and_keyless_openalex_stay_out_of_stage1() -> None:
    parsed = ParsedSource(
        raw_text="Author, A. (2021). Paper. Journal.",
        title="Paper",
        year=2021,
    )
    keys = {
        "wos": "wos-free-key",
        "wos_tier": "starter_free",
        "semantic_scholar": "s2-key",
    }
    active, _ = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys=keys
    )
    stages = sched.build_execution_plan(
        active,
        parsed,
        api_keys=keys,
        polite_email=None,
        strong_match_enabled=True,
        auto_order=True,
        source_index=0,
        concurrency=3,
        max_concurrent_apis=5,
    )
    assert _ids(stages)[0] == ["crossref"]
    assert _ids(stages)[1][:4] == ["semantic_scholar", "wos", "openalex", "openaire"]


def test_strong_match_base_beats_s2_when_openaire_unauthenticated() -> None:
    parsed = ParsedSource(raw_text="Author (2021). Paper.", title="Paper", year=2021)
    keys = {"base": "b-key", "semantic_scholar": "s2-key"}
    active, _ = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys=keys
    )
    stages = sched.build_execution_plan(
        active,
        parsed,
        api_keys=keys,
        polite_email=None,
        strong_match_enabled=True,
        auto_order=True,
        source_index=0,
        concurrency=3,
        max_concurrent_apis=5,
    )
    assert _ids(stages)[1][:2] == ["base", "semantic_scholar"]


def test_strong_match_arxiv_id_gets_solo_stage0_fast_path() -> None:
    parsed = ParsedSource(
        raw_text="Doe (2023). Preprint. arXiv:2301.12345",
        title="Preprint",
        year=2023,
    )
    active, _ = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys={}
    )
    stages = sched.build_execution_plan(
        active,
        parsed,
        api_keys={},
        polite_email=None,
        strong_match_enabled=True,
        auto_order=True,
        source_index=0,
        concurrency=3,
        max_concurrent_apis=5,
    )
    assert _ids(stages)[0] == ["arxiv"]
    assert _ids(stages)[1] == ["crossref"]


def test_strong_match_respects_max_concurrent_apis_cap_on_stage1() -> None:
    parsed = ParsedSource(raw_text="Author (2021). Paper.", title="Paper", year=2021)
    keys = {
        "openaire": "oa-token",
        "wos": "wos-key",
        "wos_tier": "starter_institutional",
    }
    active, _ = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys=keys
    )
    stages = sched.build_execution_plan(
        active,
        parsed,
        api_keys=keys,
        polite_email="a@b.edu",
        strong_match_enabled=True,
        auto_order=True,
        source_index=0,
        concurrency=3,
        max_concurrent_apis=2,
    )
    assert len(stages[0]) == 2
    assert _ids(stages)[0] == ["crossref", "openaire"]
    assert "wos" in _ids(stages)[1]
    assert "openalex" in _ids(stages)[1]


def test_parked_tier1_db_is_demoted_out_of_stage1() -> None:
    parsed = ParsedSource(raw_text="Author (2021). Paper.", title="Paper", year=2021)
    keys = {"openaire": "oa-token"}
    active, _ = sched.partition_verifiers(
        _all_enabled_configs(), _dummy_registry(), parsed, api_keys=keys
    )
    stages = sched.build_execution_plan(
        active,
        parsed,
        api_keys=keys,
        polite_email="a@b.edu",
        strong_match_enabled=True,
        auto_order=True,
        source_index=0,
        concurrency=3,
        max_concurrent_apis=5,
        is_parked_fn=lambda db_id: db_id == "openaire",
    )
    assert "openaire" not in _ids(stages)[0]
    assert _ids(stages)[1][-1] == "openaire"


# --- Even-spaced rotation & fast/slow interleaving (Strong Match OFF) -------


def test_rotate_evenly_achieves_optimal_peak_for_8_dbs_3_sources() -> None:
    items = list(range(8))
    windows = [set(sched.rotate_evenly(items, i, concurrency=3)[:5]) for i in range(3)]
    # Exact starting offsets: 0, 2, 5
    assert [sched.rotate_evenly(items, i, 3)[0] for i in range(3)] == [0, 2, 5]
    # Every DB appears in at most 2 of the 3 initial 5-slot windows
    for db in items:
        assert sum(1 for w in windows if db in w) <= 2


def test_rotate_evenly_handles_all_concurrency_ranges() -> None:
    items = list(range(8))
    # C = 1 → no rotation
    assert sched.rotate_evenly(items, 4, concurrency=1) == items
    # C = 5, N = 8 → evenly spaced starts 0, 1, 3, 4, 6
    assert [sched.rotate_evenly(items, i, 5)[0] for i in range(5)] == [0, 1, 3, 4, 6]
    # C > N (e.g., C = 10, N = 8) → round-robin 0..7, 0, 1
    assert [sched.rotate_evenly(items, i, 10)[0] for i in range(10)] == [
        0, 1, 2, 3, 4, 5, 6, 7, 0, 1
    ]


def test_interleave_slow_and_fast_separates_slow_dbs_around_ring() -> None:
    # 3 slow DBs (crossref anon, openaire anon, s2 anon) + 5 fast DBs
    dbs = ["openalex", "crossref", "openaire", "semantic_scholar", "europe_pmc", "trdizin", "open_library", "pubmed"]
    slow_set = {"crossref", "openaire", "semantic_scholar"}
    interleaved = sched.interleave_slow_and_fast(dbs, lambda d: d in slow_set)
    assert set(interleaved) == set(dbs)
    # No two slow DBs should be adjacent even wrapping around the ring
    n = len(interleaved)
    for idx in range(n):
        if interleaved[idx] in slow_set:
            assert interleaved[(idx + 1) % n] not in slow_set


# --- End-to-end orchestrator integration ------------------------------------


@pytest.fixture()
def orch_events(monkeypatch):
    sent: list[tuple[str, dict[str, Any]]] = []

    async def broadcast(event_type, data):
        sent.append((event_type, data))

    async def send_log(*args, **kwargs):
        pass

    monkeypatch.setattr(orch.manager, "broadcast", broadcast)
    monkeypatch.setattr(orch.manager, "send_log", send_log)
    return sent


def test_orchestrator_strong_match_skips_stage2_without_calling_scarce_dbs(
    monkeypatch, orch_events
) -> None:
    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(
            update={
                "strong_match_enabled": True,
                "auto_database_order": True,
                "api_keys": {"wos": "free-key", "wos_tier": "starter_free"},
            }
        ),
    )

    called: list[str] = []

    def make_verifier(db_id: str, strong: bool = False):
        async def search(source, **kwargs):
            called.append(db_id)
            if strong:
                return MatchResult(
                    database=db_id,
                    title=source.title,
                    score=1.0,
                    raw_score=1.2,
                    match_details=MatchDetails(title_similarity=1.0),
                )
            return None

        return search

    registry = {
        db.id: (db.name, make_verifier(db.id, strong=(db.id == "crossref")))
        for db in AppSettings.default().databases
    }
    monkeypatch.setattr(orch, "_verifier_registry", lambda: registry)

    parsed = ParsedSource(
        raw_text="Author, A. (2021). Exact Match Paper. Nature.",
        title="Exact Match Paper",
        year=2021,
    )
    enabled = _all_enabled_configs()

    res = asyncio.run(
        orch._run_tier1_apis(
            "a" * 16,
            "s1",
            parsed,
            {"wos": "free-key", "wos_tier": "starter_free"},
            enabled,
            asyncio.Semaphore(5),
            search_timeout=10,
            source_index=1,
            job_id="j1",
        )
    )

    # Only Stage-1 core DBs were allowed to run; OpenAlex (daily-budgeted),
    # WoS Free, OpenAIRE Anon, S2, PubMed, BASE (keyless), and arXiv (no ID)
    # were never invoked!
    assert set(called) == {"crossref"}
    assert "openalex" not in called
    assert "wos" not in called
    assert "openaire" not in called
    assert "semantic_scholar" not in called
    assert "base" not in called
    assert "arxiv" not in called
    assert len(res["matches"]) == 1

    statuses = {d["database"]: d["db_status"] for t, d in orch_events if t == "verify_db_checked"}
    assert statuses["OpenAlex"] == "skipped"
    assert statuses["Web of Science"] == "skipped"
    assert statuses["OpenAIRE"] == "skipped"
    assert statuses["BASE"] == "skipped"
    assert statuses["arXiv"] == "skipped"


def test_orchestrator_strong_match_runs_stage2_on_stage1_miss(
    monkeypatch, orch_events
) -> None:
    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(
            update={
                "strong_match_enabled": True,
                "auto_database_order": True,
                "api_keys": {"wos": "free-key", "wos_tier": "starter_free"},
            }
        ),
    )

    called: list[str] = []

    def make_verifier(db_id: str, strong: bool = False):
        async def search(source, **kwargs):
            called.append(db_id)
            if strong:
                return MatchResult(
                    database=db_id,
                    title=source.title,
                    score=1.0,
                    raw_score=1.1,
                    match_details=MatchDetails(title_similarity=1.0),
                )
            return None

        return search

    # Stage 1 misses, WoS Free rescues in Stage 2!
    registry = {
        db.id: (db.name, make_verifier(db.id, strong=(db.id == "wos")))
        for db in AppSettings.default().databases
    }
    monkeypatch.setattr(orch, "_verifier_registry", lambda: registry)

    parsed = ParsedSource(
        raw_text="Author, A. (2021). Hard Paper. Niche Journal.",
        title="Hard Paper",
        year=2021,
    )

    res = asyncio.run(
        orch._run_tier1_apis(
            "a" * 16,
            "s2",
            parsed,
            {"wos": "free-key", "wos_tier": "starter_free"},
            _all_enabled_configs(),
            asyncio.Semaphore(5),
            search_timeout=10,
            source_index=0,
            job_id="j2",
        )
    )

    assert "openalex" in called and "crossref" in called
    assert "wos" in called
    assert "base" not in called  # keyless BASE still pre-skipped
    assert "arxiv" not in called  # ID-less arXiv still pre-skipped
    assert any(m.database == "wos" for m in res["matches"])


def test_orchestrator_manual_order_when_auto_order_disabled(
    monkeypatch, orch_events
) -> None:
    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(
            update={
                "strong_match_enabled": True,
                "auto_database_order": False,
                "max_concurrent_apis": 2,
            }
        ),
    )

    called: list[str] = []

    def make_verifier(db_id: str, strong: bool = False):
        async def search(source, **kwargs):
            called.append(db_id)
            if strong:
                return MatchResult(
                    database=db_id,
                    title=source.title,
                    score=1.0,
                    raw_score=1.1,
                    match_details=MatchDetails(title_similarity=1.0),
                )
            return None

        return search

    # User manually put TRDizin first and Open Library second!
    manual_enabled = {
        "trdizin": DatabaseConfig(id="trdizin", name="TRDizin", enabled=True),
        "open_library": DatabaseConfig(id="open_library", name="Open Library", enabled=True),
        "crossref": DatabaseConfig(id="crossref", name="Crossref", enabled=True),
        "openalex": DatabaseConfig(id="openalex", name="OpenAlex", enabled=True),
    }
    registry = {
        db_id: (cfg.name, make_verifier(db_id, strong=(db_id == "trdizin")))
        for db_id, cfg in manual_enabled.items()
    }
    monkeypatch.setattr(orch, "_verifier_registry", lambda: registry)

    parsed = ParsedSource(raw_text="Yilmaz (2021). Turkish Paper.", title="Turkish Paper")
    asyncio.run(
        orch._run_tier1_apis(
            "a" * 16,
            "s3",
            parsed,
            {},
            manual_enabled,
            asyncio.Semaphore(2),  # Stage 1 capped at min(3, 2) = 2 manual DBs
            search_timeout=10,
            source_index=0,
            job_id="j3",
        )
    )
    # Only the user's top 2 manual DBs ran before TRDizin strong-matched!
    assert set(called) <= {"trdizin", "open_library"}
    assert "openalex" not in called


def test_is_strong_match_requires_both_valid_decision_and_saturated_score(
    monkeypatch,
) -> None:
    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(update={"strong_match_enabled": True}),
    )

    parsed = ParsedSource(
        raw_text="Smith, J. (2021). Exact Match Paper. Nature.",
        title="Exact Match Paper",
        authors=["Smith, J."],
        year=2021,
        journal="Nature",
        parse_confidence=0.9,
    )

    # 1. Saturated score + matching title, but missing journal -> "citation", NOT strong match
    missing_journal = MatchResult(
        database="OpenAlex",
        title="Exact Match Paper",
        authors=["Smith, J."],
        year=2021,
        journal="",
        score=1.0,
        raw_score=1.2,
        match_details=MatchDetails(title_similarity=1.0),
    )
    assert orch._is_strong_match(parsed, missing_journal) is False
    assert orch._has_saturated_match(parsed, [missing_journal]) is False

    # 2. Saturated score + matching title + journal, but mismatched author -> "citation", NOT strong match
    wrong_author = MatchResult(
        database="OpenAlex",
        title="Exact Match Paper",
        authors=["Doe, A."],
        year=2021,
        journal="Nature",
        score=1.0,
        raw_score=1.05,
        match_details=MatchDetails(title_similarity=1.0),
    )
    assert orch._is_strong_match(parsed, wrong_author) is False

    # 3. "valid" decision, but score < 1.0 -> NOT strong match (hybrid criterion)
    valid_unsaturated = MatchResult(
        database="OpenAlex",
        title="Exact Match Paper",
        authors=["Smith, J."],
        year=None,
        journal="Nature",
        score=0.95,
        raw_score=0.95,
        match_details=MatchDetails(title_similarity=0.92),
    )
    assert orch._is_strong_match(parsed, valid_unsaturated) is False
    assert orch._has_saturated_match(parsed, [valid_unsaturated]) is False

    # 4. Both "valid" decision AND score >= 1.0 -> strong match!
    valid_saturated = MatchResult(
        database="Crossref",
        title="Exact Match Paper",
        authors=["Smith, J."],
        year=2021,
        journal="Nature",
        score=1.0,
        raw_score=1.2,
        match_details=MatchDetails(title_similarity=1.0),
    )
    assert orch._is_strong_match(parsed, valid_saturated) is True
    assert orch._has_saturated_match(parsed, [valid_saturated]) is True


def test_orchestrator_stage1_saturated_citation_runs_stage2_for_valid_rescue(
    monkeypatch, orch_events
) -> None:
    base = settings_store.get_current_settings()
    monkeypatch.setattr(
        settings_store,
        "_current_settings",
        base.model_copy(
            update={
                "strong_match_enabled": True,
                "auto_database_order": True,
                "api_keys": {"wos": "free-key", "wos_tier": "starter_free"},
            }
        ),
    )

    called: list[str] = []

    def make_verifier(db_id: str):
        async def search(source, **kwargs):
            called.append(db_id)
            if db_id == "openalex":
                # Saturated score (1.0) + exact title, but missing journal -> "citation"
                return MatchResult(
                    database="openalex",
                    title=source.title,
                    authors=list(source.authors),
                    year=source.year,
                    journal="",
                    score=1.0,
                    raw_score=1.2,
                    match_details=MatchDetails(title_similarity=1.0),
                )
            if db_id == "wos":
                # Stage 2 rescues with matching journal -> "valid" + score 1.0
                return MatchResult(
                    database="wos",
                    title=source.title,
                    authors=list(source.authors),
                    year=source.year,
                    journal=source.journal or "",
                    score=1.0,
                    raw_score=1.3,
                    match_details=MatchDetails(title_similarity=1.0),
                )
            return None

        return search

    registry = {
        db.id: (db.name, make_verifier(db.id))
        for db in AppSettings.default().databases
    }
    monkeypatch.setattr(orch, "_verifier_registry", lambda: registry)

    parsed = ParsedSource(
        raw_text="Smith, J. (2021). Preprint Without Venue. Nature.",
        title="Preprint Without Venue",
        authors=["Smith, J."],
        year=2021,
        journal="Nature",
        parse_confidence=0.9,
    )

    res = asyncio.run(
        orch._run_tier1_apis(
            "a" * 16,
            "s-valid-rescue",
            parsed,
            {"wos": "free-key", "wos_tier": "starter_free"},
            _all_enabled_configs(),
            asyncio.Semaphore(5),
            search_timeout=10,
            source_index=0,
            job_id="j-valid-rescue",
        )
    )

    # Stage 1's saturated "citation" match did NOT short-circuit; Stage 2 ran and WoS rescued!
    assert "openalex" in called
    assert "wos" in called
    assert any(m.database == "wos" for m in res["matches"])
