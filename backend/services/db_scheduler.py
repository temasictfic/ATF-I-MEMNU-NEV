"""Dynamic key-aware database ordering, pre-flight filtering, and scheduling.

Centralizes how enabled verification databases are filtered, prioritized,
staged (when Strong Match is enabled), and interleaved/rotated (when Strong
Match is disabled) across concurrent sources and parallel API slots.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from models.settings import DatabaseConfig
from models.source import ParsedSource
from utils.doi_extractor import extract_arxiv_id

T = TypeVar("T")
VerifierEntry = tuple[str, str, Any]  # (db_id, display_name, search_fn)

# Databases whose upstream API refuses unauthenticated requests outright.
# When enabled without an API key they return None immediately without HTTP
# traffic, so excluding them up front keeps Top-5 slots and rotation math clean.
_KEY_REQUIRED_DBS: frozenset[str] = frozenset({"wos", "base"})

# Inter-request pacing threshold (seconds) above which a database is treated as
# "slow" for fast/slow ring interleaving under concurrent source verification.
_SLOW_PACE_THRESHOLD_SECONDS: float = 1.0


def has_arxiv_identifier(parsed: ParsedSource) -> bool:
    """Return True when the citation contains an arXiv ID or arXiv URL."""
    return bool(
        extract_arxiv_id(parsed.url or "") or extract_arxiv_id(parsed.raw_text)
    )


def partition_verifiers(
    enabled_db_configs: dict[str, DatabaseConfig],
    verifier_registry: dict[str, tuple[str, Any]],
    parsed: ParsedSource,
    api_keys: dict[str, str],
    *,
    restricted_db_ids: set[str] | None = None,
) -> tuple[list[VerifierEntry], list[VerifierEntry]]:
    """Split enabled verifiers into ``(active, pre_skipped)`` for one source.

    Pre-skipped databases are not scheduled and do not distort rotation or
    stage sizing:
      - ``wos`` / ``base`` when no API key is configured.
      - ``arxiv`` when the citation has no arXiv ID/URL (arXiv verifier is
        ID-only and returns ``None`` immediately without one).

    When ``restricted_db_ids`` is given (short-timeout retry pass), only DBs in
    that set are considered and unrequested DBs are omitted rather than
    reported as pre-skipped.
    """
    arxiv_present = has_arxiv_identifier(parsed)
    active: list[VerifierEntry] = []
    pre_skipped: list[VerifierEntry] = []

    for db_id in enabled_db_configs:
        if restricted_db_ids is not None and db_id not in restricted_db_ids:
            continue
        entry = verifier_registry.get(db_id)
        if not entry:
            continue
        verifier_entry: VerifierEntry = (db_id, entry[0], entry[1])

        if db_id in _KEY_REQUIRED_DBS and not (api_keys.get(db_id) or "").strip():
            if restricted_db_ids is None:
                pre_skipped.append(verifier_entry)
            continue

        if db_id == "arxiv" and not arxiv_present:
            if restricted_db_ids is None:
                pre_skipped.append(verifier_entry)
            continue

        active.append(verifier_entry)

    return active, pre_skipped


def effective_pace_seconds(
    db_id: str,
    api_keys: dict[str, str],
    polite_email: str | None,
) -> float:
    """Return the effective per-request pacing (seconds) for ``db_id``."""
    has_openaire_token = bool((api_keys.get("openaire") or "").strip())
    has_wos_key = bool((api_keys.get("wos") or "").strip())
    wos_is_institutional = (
        has_wos_key
        and (api_keys.get("wos_tier") or "").strip() == "starter_institutional"
    )
    has_pubmed_key = bool((api_keys.get("pubmed") or "").strip())
    has_polite_email = bool((polite_email or "").strip())

    if db_id == "openalex":
        return 0.15
    if db_id == "wos":
        return 0.21 if wos_is_institutional else 1.0
    if db_id == "crossref":
        return 0.35 if has_polite_email else 1.0
    if db_id == "openaire":
        return 0.50 if has_openaire_token else 1.0
    if db_id == "europe_pmc":
        return 0.50
    if db_id == "trdizin":
        return 0.50
    if db_id == "open_library":
        return 0.60
    if db_id == "pubmed":
        return 0.12 if has_pubmed_key else 0.45
    if db_id == "semantic_scholar":
        return 1.0
    if db_id == "base":
        return 1.0
    if db_id == "arxiv":
        return 3.0
    return 1.0


def database_priority_key(
    db_id: str,
    api_keys: dict[str, str],
    polite_email: str | None,
    *,
    has_doi: bool = False,
    has_arxiv_id: bool = False,
    is_parked: bool = False,
) -> tuple[int, int, int]:
    """Return a sortable ``(park_bucket, tier, sub_priority)`` key.

    Mirrors ``frontend/src/lib/utils/database-order.ts`` for credential-based
    ordering, with runtime refinements for DOI presence, arXiv ID fast-path,
    and active rate-limiter park state.
    """
    park_bucket = 1 if is_parked else 0

    has_openaire_token = bool((api_keys.get("openaire") or "").strip())
    has_openalex_key = bool((api_keys.get("openalex") or "").strip())
    has_wos_key = bool((api_keys.get("wos") or "").strip())
    wos_is_institutional = (
        has_wos_key
        and (api_keys.get("wos_tier") or "").strip() == "starter_institutional"
    )
    has_s2_key = bool((api_keys.get("semantic_scholar") or "").strip())
    has_base_key = bool((api_keys.get("base") or "").strip())

    # Tier 0: Direct arXiv ID lookup when the source carries an arXiv ID/URL
    if db_id == "arxiv" and has_arxiv_id:
        return (park_bucket, 0, 0)

    # Tier 1: Fast, high-yield, high-quota core (eligible for Stage-1 probe).
    # OpenAlex is intentionally kept out of Stage 1 because its search API is
    # daily-budget metered ($0.10/day anon ≈ 100 searches; $1/day free key ≈
    # 1,000 searches); letting Crossref / authenticated OpenAIRE / Institutional
    # WoS resolve easy citations first stretches OpenAlex's daily budget 3–10×.
    if db_id == "crossref":
        return (park_bucket, 1, 0)
    if db_id == "openaire" and has_openaire_token:
        return (park_bucket, 1, 1)
    if db_id == "wos" and wos_is_institutional:
        return (park_bucket, 1, 2)

    # Tier 2: High-yield keyed databases (first Stage-2 fallbacks on Stage-1 misses)
    if db_id == "openalex" and has_openalex_key:
        return (park_bucket, 2, 0)  # $1/day free key (~1,000 searches + free DOI)
    if db_id == "semantic_scholar" and has_s2_key:
        return (park_bucket, 2, 1 if has_openaire_token else 2)
    if db_id == "base" and has_base_key:
        return (park_bucket, 2, 2 if has_openaire_token else 1)

    # Tier 3: High-value but scarce/fragile quota — kept out of Stage-1 core
    # bursts so Strong Match preserves their budget for Stage-1 misses.
    if db_id == "wos" and has_wos_key:
        return (park_bucket, 3, 0)  # starter_free (50 req/day)
    if db_id == "openalex":
        return (park_bucket, 3, 1)  # anonymous ($0.10/day ≈ 100 searches + free DOI)
    if db_id == "openaire":
        return (park_bucket, 3, 2)  # anonymous (60 req/hr)
    if db_id == "semantic_scholar":
        return (park_bucket, 3, 3)  # anonymous shared pool (5-min park on 429)

    # Tier 4: Fast, uncapped free DBs (unique coverage or biomed backup)
    if db_id == "europe_pmc":
        if not has_openaire_token or has_doi:
            return (park_bucket, 4, 0)
        return (park_bucket, 4, 2)
    if db_id == "trdizin":
        return (park_bucket, 4, 0 if (has_openaire_token and not has_doi) else 1)
    if db_id == "open_library":
        return (park_bucket, 4, 1 if (has_openaire_token and not has_doi) else 2)

    # Tier 5: High-overlap, multi-request fallback
    if db_id == "pubmed":
        return (park_bucket, 5, 0)

    # Tier 6: Conditional arXiv (when no ID was passed — mainly for display)
    if db_id == "arxiv":
        return (park_bucket, 6, 0)

    # Tier 7: Key-required DBs without keys
    if db_id == "base":
        return (park_bucket, 7, 0)
    if db_id == "wos":
        return (park_bucket, 7, 1)

    return (park_bucket, 4, 99)


def is_tier1_core(
    db_id: str,
    api_keys: dict[str, str],
    polite_email: str | None,
    *,
    is_parked: bool = False,
) -> bool:
    """Return True if ``db_id`` belongs to the fast, high-quota Stage-1 core."""
    if is_parked:
        return False
    _, tier, _ = database_priority_key(
        db_id, api_keys, polite_email, is_parked=False
    )
    return tier == 1


def interleave_slow_and_fast(
    items: list[T],
    is_slow_fn: Callable[[T], bool],
) -> list[T]:
    """Spread slow-paced items evenly among fast-paced items around the ring.

    Prevents slow databases (≥1.0 s pace) from clumping inside the same
    parallel API window when Strong Match is off and sources rotate around the
    ring. Preserves the relative order within both groups.
    """
    slow = [x for x in items if is_slow_fn(x)]
    fast = [x for x in items if not is_slow_fn(x)]
    if not slow or not fast:
        return list(items)

    n = len(items)
    small, large = (slow, fast) if len(slow) <= len(fast) else (fast, slow)
    k = len(small)
    small_positions = {(i * n) // k: small[i] for i in range(k)}

    result: list[T] = []
    large_iter = iter(large)
    for idx in range(n):
        if idx in small_positions:
            result.append(small_positions[idx])
        else:
            result.append(next(large_iter))
    return result


def rotate_evenly(items: list[T], source_index: int, concurrency: int) -> list[T]:
    """Rotate ``items`` with exact even spacing across ``concurrency`` sources.

    Avoids the integer-truncation clumping of ``stride = N // C`` (e.g. for
    ``N = 8, C = 3``, ``8 // 3 = 2`` gave offsets ``0, 2, 4`` which still hit
    index 4 three times; exact spacing yields ``0, 2, 5`` with max 2 hits).
    When ``concurrency > N``, falls back to round-robin ``source_index % N``.
    """
    n = len(items)
    if n <= 1 or concurrency <= 1:
        return list(items)
    if concurrency <= n:
        offset = ((source_index % concurrency) * n) // concurrency
    else:
        offset = source_index % n
    return items[offset:] + items[:offset]


def build_execution_plan(
    active: list[VerifierEntry],
    parsed: ParsedSource,
    api_keys: dict[str, str],
    polite_email: str | None,
    *,
    strong_match_enabled: bool,
    auto_order: bool,
    source_index: int,
    concurrency: int,
    max_concurrent_apis: int,
    is_retry: bool = False,
    is_parked_fn: Callable[[str], bool] | None = None,
) -> list[list[VerifierEntry]]:
    """Build ordered execution stages for ``active`` verifiers.

    - **Strong Match ON (main pass):**
      No full-list rotation (which would push low-yield DBs ahead of the core).
      Splits into sequential stages:
        * Stage 0 (optional): ``arxiv`` alone when the citation has an arXiv ID.
        * Stage 1 (Fast Core Probe): high-throughput, uncapped/high-quota
          Tier-1 DBs (Crossref, authenticated OpenAIRE, Institutional WoS)
          capped at ``max_concurrent_apis`` — or the user's first
          ``min(3, max_apis)`` DBs when ``auto_order`` is off.
        * Stage 2 (Fallback): all remaining DBs at full ``max_concurrent_apis``
          width, starting with keyed OpenAlex ($1/day), keyed S2/BASE, and
          scarce-quota DBs (WoS Free, anonymous OpenAlex, anonymous OpenAIRE,
          anonymous S2) that are only spent on Stage-1 misses.
    - **Strong Match OFF (or retry pass):**
      Single parallel stage. When ``concurrency > 1`` and Strong Match is off,
      interleaves slow (≥1.0 s) and fast DBs and rotates with exact even
      spacing across concurrent sources to flatten per-host bursts.
    """
    if not active:
        return []

    check_parked = is_parked_fn or (lambda _db_id: False)
    has_doi = bool((parsed.doi or "").strip())
    arxiv_present = has_arxiv_identifier(parsed)
    safe_max_apis = max(1, max_concurrent_apis)
    safe_concurrency = max(1, concurrency)

    if auto_order:
        ordered = [
            entry
            for _, entry in sorted(
                enumerate(active),
                key=lambda pair: (
                    database_priority_key(
                        pair[1][0],
                        api_keys,
                        polite_email,
                        has_doi=has_doi,
                        has_arxiv_id=arxiv_present,
                        is_parked=check_parked(pair[1][0]),
                    ),
                    pair[0],
                ),
            )
        ]
    else:
        ordered = list(active)
        if arxiv_present and strong_match_enabled and not is_retry:
            # Even in manual order, an explicit arXiv ID is an instant direct
            # lookup — place it first so Strong Match can resolve in 1 call.
            arxiv_entries = [e for e in ordered if e[0] == "arxiv"]
            if arxiv_entries:
                ordered = arxiv_entries + [e for e in ordered if e[0] != "arxiv"]

    if is_retry or not strong_match_enabled:
        if not strong_match_enabled and safe_concurrency > 1 and len(ordered) > 1:
            ordered = interleave_slow_and_fast(
                ordered,
                lambda entry: (
                    effective_pace_seconds(entry[0], api_keys, polite_email)
                    >= _SLOW_PACE_THRESHOLD_SECONDS
                ),
            )
            ordered = rotate_evenly(ordered, source_index, safe_concurrency)
        return [ordered]

    # Strong Match ON (main pass): build sequential stages.
    stages: list[list[VerifierEntry]] = []
    remaining = ordered

    if arxiv_present and remaining and remaining[0][0] == "arxiv":
        stages.append([remaining[0]])
        remaining = remaining[1:]

    if not remaining:
        return stages

    if auto_order:
        tier1 = [
            e
            for e in remaining
            if is_tier1_core(
                e[0],
                api_keys,
                polite_email,
                is_parked=check_parked(e[0]),
            )
        ]
        if tier1:
            stage1 = tier1[:safe_max_apis]
            stage1_ids = {e[0] for e in stage1}
            stage2 = [e for e in remaining if e[0] not in stage1_ids]
        else:
            probe_width = min(2, safe_max_apis)
            stage1 = remaining[:probe_width]
            stage2 = remaining[probe_width:]
    else:
        probe_width = min(3, safe_max_apis)
        stage1 = remaining[:probe_width]
        stage2 = remaining[probe_width:]

    if stage1:
        stages.append(stage1)
    if stage2:
        stages.append(stage2)

    return stages
