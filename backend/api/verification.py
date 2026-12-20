"""Verification endpoints.

Cache I/O and the in-memory job/result dicts have been extracted to
:mod:`services.cache_store` and :mod:`services.job_store` respectively, so
this module no longer cross-imports api.parsing or holds module-level state
that anyone else has to import. That breaks the parsing↔verification and
verification↔orchestrator cycles.
"""

import asyncio
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException
from models.source import SourceRectangle
from models.verification_result import (
    DecisionTag,
    MatchResult,
    TagKey,
)
from pydantic import BaseModel
from services.cache_store import (
    load_sources_for_pdf_async,
    load_verify_cache_async,
    merge_into_verify_cache,
    snapshot_settled,
)
from services.background_tasks import spawn
from services.job_store import prune_completed_jobs, verify_jobs, verify_results
from services.scoring_constants import LOW_PARSE_CONFIDENCE_THRESHOLD
from services.search_urls import build_search_url

from api.websocket import manager

router = APIRouter()


class VerifySourceRequest(BaseModel):
    text: str | None = None


class OverrideRequest(BaseModel):
    # User can only override to one of the three settled bands. "pending"
    # / "in_progress" are orchestrator-only lifecycle states.
    status: Literal["high", "medium", "low"]


class TagOverrideRequest(BaseModel):
    tag: TagKey
    state: bool | None  # None clears the override


class DecisionOverrideRequest(BaseModel):
    decision: DecisionTag | None  # None clears the override


class VerifyBatchRequest(BaseModel):
    pdf_ids: list[str]
    texts: dict[str, str] = {}
    excluded_ids: list[str] = []


@router.post("/verify/batch")
async def start_batch_verification(request: VerifyBatchRequest):
    prune_completed_jobs()
    job_id = str(uuid.uuid4())[:8]
    verify_jobs[job_id] = {
        "status": "running",
        "pdfs": request.pdf_ids,
        "completed_pdfs": set(),
    }

    spawn(
        _verify_batch(job_id, request.pdf_ids, request.texts, set(request.excluded_ids)),
        name=f"verify-batch-{job_id}",
    )
    return {"job_id": job_id}


async def _load_sources_or_empty(pdf_id: str) -> list[SourceRectangle]:
    """Load cached sources for a PDF. Used everywhere pdf_store was used before."""
    sources = await load_sources_for_pdf_async(pdf_id)
    return sources if sources is not None else []


async def _verify_batch(job_id: str, pdf_ids: list[str], texts: dict[str, str], excluded_ids: set[str]):
    from services.verification_orchestrator import (
        batch_cancelled,
        begin_batch,
        end_batch,
        verify_pdf_sources_filtered,
    )

    await manager.send_log("info", f"Starting batch verification for {len(pdf_ids)} PDFs")
    begin_batch(job_id)

    try:
        for pid in pdf_ids:
            if batch_cancelled(job_id):
                break
            sources = await _load_sources_or_empty(pid)
            if not sources:
                continue
            try:
                await verify_pdf_sources_filtered(
                    pid, sources, verify_results, texts, excluded_ids, job_id=job_id,
                )
            except Exception as e:  # noqa: BLE001
                await manager.send_log("error", f"Verification failed for {pid}: {e}")
            finally:
                verify_jobs[job_id]["completed_pdfs"].add(pid)

        verify_jobs[job_id]["status"] = "cancelled" if batch_cancelled(job_id) else "done"
        await manager.send_log("success", f"Batch verification {verify_jobs[job_id]['status']}")
    except Exception as e:
        verify_jobs[job_id]["status"] = "failed"
        verify_jobs[job_id]["error"] = str(e)
        await manager.send_log("error", f"Batch verification job failed: {e}")
        raise
    finally:
        end_batch(job_id)


@router.post("/verify/source/{pdf_id}/{source_id}")
async def reverify_source(pdf_id: str, source_id: str, request: VerifySourceRequest):
    sources = await _load_sources_or_empty(pdf_id)
    if not sources:
        raise HTTPException(status_code=404, detail="PDF not found")

    source = next((s for s in sources if s.id == source_id), None)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    from services.verification_orchestrator import _register_task, request_cancel

    # Cancel any in-flight run for this source so the replacement doesn't race
    # on `previous_result` or burn duplicate API quota.
    request_cancel(source_id)

    # Mint a job_id for this single-source run so WS broadcasts can be tagged
    # and the renderer can drop late events from a superseded run.
    prune_completed_jobs()
    job_id = str(uuid.uuid4())[:8]
    verify_jobs[job_id] = {"status": "running", "pdfs": [pdf_id], "completed_pdfs": set()}

    # Use the edited text if one was provided. A blank string means "no
    # edit" (the renderer used to send "" for untouched cards, which made the
    # backend verify an empty query instead of the stored source text).
    edited = bool(request.text and request.text.strip())
    text = request.text.strip() if edited else source.text
    task = spawn(
        _reverify_source_job(job_id, pdf_id, source_id, text, text_is_clean=edited),
        name=f"verify-source-{source_id}",
    )
    _register_task(source_id, task)
    return {"job_id": job_id}


async def _reverify_source_job(
    job_id: str,
    pdf_id: str,
    source_id: str,
    text: str,
    text_is_clean: bool = False,
) -> None:
    """Run a single-source job with the same terminal lifecycle as PDF jobs."""
    from services.verification_orchestrator import verify_single_source

    try:
        await verify_single_source(
            pdf_id, source_id, text, verify_results, job_id, text_is_clean=text_is_clean
        )
        verify_jobs[job_id]["completed_pdfs"].add(pdf_id)
        verify_jobs[job_id]["status"] = "done"
    except asyncio.CancelledError:
        verify_jobs[job_id]["status"] = "cancelled"
        raise
    except Exception as e:  # noqa: BLE001
        verify_jobs[job_id]["status"] = "failed"
        verify_jobs[job_id]["error"] = str(e)
        await manager.send_log(
            "error",
            f"Source verification failed for {source_id}: {e}",
            pdf_id=pdf_id,
            source_id=source_id,
        )


async def _persist_settled(pdf_ids: list[str]) -> None:
    """Snapshot already-settled (high/medium/low) results to disk on cancel.

    Why: cancel endpoints used to return immediately and leave the disk write
    to the orchestrator's `finally` block. If the user closed the app between
    Stop and that finally running, partial results were lost. Saving here
    closes that race.

    Merges in-memory settled rows over the existing disk state so we don't
    clobber prior-run results for sources that are currently in_progress
    (their disk entry stays). in_progress rows in memory are dropped — they'd
    otherwise be finalised to low/fabricated by the trailing CancelledError
    handlers, and writing those would inflate the Fabricated pill on reload.
    All snapshots are taken before the first await, i.e. before any of those
    handlers can run.
    """
    snapshots = {pid: snapshot_settled(verify_results.get(pid) or {}) for pid in pdf_ids}
    for pid, snapshot in snapshots.items():
        if not snapshot:
            continue
        try:
            await merge_into_verify_cache(pid, snapshot)
        except Exception:  # noqa: BLE001, S110
            pass


@router.post("/verify/cancel")
async def cancel_all_verification():
    from services.verification_orchestrator import cancel_all_active
    cancel_all_active()
    await _persist_settled(list(verify_results.keys()))
    await manager.send_log("info", "Verification cancelled by user")
    return {"success": True}


@router.post("/verify/cancel/pdf/{pdf_id}")
async def cancel_pdf_verification(pdf_id: str):
    from services.verification_orchestrator import request_cancel
    request_cancel(pdf_id)
    await _persist_settled([pdf_id])
    await manager.send_log("info", f"Verification cancelled for {pdf_id}", pdf_id=pdf_id)
    return {"success": True}


@router.post("/verify/cancel/source/{source_id}")
async def cancel_source_verification(source_id: str):
    from services.verification_orchestrator import request_cancel
    request_cancel(source_id)
    # source_id alone doesn't reveal its pdf — flush every PDF that has
    # in-memory state. Cheap; each settled-row dict is small.
    await _persist_settled(list(verify_results.keys()))
    return {"success": True}


@router.get("/verify/status/{job_id}")
async def get_verify_status(job_id: str):
    if job_id not in verify_jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = verify_jobs[job_id]
    # A cancelled or failed job is finished too: its PDFs must not read as
    # "still running" forever.
    job_done = job["status"] in ("done", "cancelled", "failed")

    summaries = []
    for pdf_id in job["pdfs"]:
        results = verify_results.get(pdf_id, {})
        high = sum(1 for r in results.values() if r.status == "high")
        medium = sum(1 for r in results.values() if r.status == "medium")
        low = sum(1 for r in results.values() if r.status == "low")
        in_progress = sum(1 for r in results.values() if r.status == "in_progress")

        # A PDF is completed only once this job has finished processing it
        # (or the whole job has reached a terminal state) and no rows remain
        # in_progress — prevents queued multi-PDF batches with prior results
        # from reporting completed=True before they even start.
        completed_pdfs = job.get("completed_pdfs") or set()
        completed = in_progress == 0 and (pdf_id in completed_pdfs or job_done)

        summaries.append({
            "pdf_id": pdf_id,
            "high": high,
            "medium": medium,
            "low": low,
            "in_progress": in_progress,
            "total": len(results),
            "completed": completed,
        })

    return {"pdfs": summaries}


async def _ensure_results_hydrated(pdf_id: str) -> dict:
    """Merge disk-cached rows underneath any live in-memory rows for `pdf_id`."""
    results = verify_results.get(pdf_id)
    if results is None:
        cached = await load_verify_cache_async(pdf_id)
        if cached:
            target = verify_results.setdefault(pdf_id, {})
            for sid, res in cached.items():
                target.setdefault(sid, res)
            return target
        return {}
    return results


@router.get("/verify/results/{pdf_id}")
async def get_verify_results(pdf_id: str):
    results = await _ensure_results_hydrated(pdf_id)
    return {"results": {k: v.model_dump() for k, v in results.items()}}


@router.put("/verify/override/{pdf_id}/{source_id}")
async def override_status(pdf_id: str, source_id: str, request: OverrideRequest):
    await _ensure_results_hydrated(pdf_id)
    if pdf_id not in verify_results or source_id not in verify_results[pdf_id]:
        raise HTTPException(status_code=404, detail="Result not found")

    verify_results[pdf_id][source_id].status = request.status

    # Recalculate counts
    results = verify_results[pdf_id]
    high = sum(1 for r in results.values() if r.status == "high")
    medium = sum(1 for r in results.values() if r.status == "medium")
    low = sum(1 for r in results.values() if r.status == "low")

    await manager.broadcast("verify_pdf_updated", {
        "pdf_id": pdf_id,
        "high": high,
        "medium": medium,
        "low": low,
    })
    await manager.send_log(
        "info",
        f"Source [{source_id}] status overridden to {request.status.upper()}",
        pdf_id=pdf_id,
        source_id=source_id,
    )

    # Persist updated settled results to disk cache
    settled = snapshot_settled(verify_results[pdf_id])
    if settled:
        await merge_into_verify_cache(pdf_id, settled)

    return {"success": True}


@router.post("/verify/tag-override/{pdf_id}/{source_id}")
async def set_tag_override(pdf_id: str, source_id: str, request: TagOverrideRequest):
    """Store per-tag ON/OFF overrides for a source card.

    state=True  → force ON
    state=False → force OFF
    state=None  → clear override (revert to default-derived state)

    Changing a field tag returns decision classification to automatic mode, so
    the updated tags can determine the source's decision again.
    """
    # Pydantic's Literal[TagKey] already validates request.tag at parse time;
    # an unknown tag yields a 422 before this handler runs.
    if pdf_id not in verify_results or source_id not in verify_results[pdf_id]:
        raise HTTPException(status_code=404, detail="Result not found")

    existing = verify_results[pdf_id][source_id]
    if request.state is None:
        existing.tag_overrides.pop(request.tag, None)
    else:
        existing.tag_overrides[request.tag] = request.state
    existing.decision_tag_override = None

    settled = snapshot_settled(verify_results[pdf_id])
    if settled:
        await merge_into_verify_cache(pdf_id, settled)

    await manager.broadcast("verify_source_done", {
        "pdf_id": pdf_id,
        "source_id": source_id,
        "status": existing.status,
        "problem_tags": existing.problem_tags,
        "decision_tag": existing.decision_tag,
        "decision_tag_override": existing.decision_tag_override,
        "tag_overrides": existing.tag_overrides,
        "url_liveness": existing.url_liveness,
        "best_match": existing.best_match.model_dump() if existing.best_match else None,
        "all_results": [m.model_dump() for m in existing.all_results],
        "databases_searched": list(existing.databases_searched),
        "scholar_url": existing.scholar_url,
        "google_url": existing.google_url,
    })

    return {"success": True}


@router.post("/verify/decision-override/{pdf_id}/{source_id}")
async def set_decision_override(pdf_id: str, source_id: str, request: DecisionOverrideRequest):
    """Store the user's three-state decision-tag override for a source.

    decision="valid" | "citation" | "fabricated" → force that decision state
    decision=None                                → clear override (use classify_decision)
    """
    # Pydantic's `DecisionTag | None` already validates request.decision at
    # parse time; an unknown value yields a 422 before this handler runs.
    if pdf_id not in verify_results or source_id not in verify_results[pdf_id]:
        raise HTTPException(status_code=404, detail="Result not found")

    existing = verify_results[pdf_id][source_id]
    existing.decision_tag_override = request.decision
    settled = snapshot_settled(verify_results[pdf_id])
    if settled:
        await merge_into_verify_cache(pdf_id, settled)

    await manager.broadcast("verify_source_done", {
        "pdf_id": pdf_id,
        "source_id": source_id,
        "status": existing.status,
        "problem_tags": existing.problem_tags,
        "decision_tag": existing.decision_tag,
        "decision_tag_override": existing.decision_tag_override,
        "tag_overrides": existing.tag_overrides,
        "url_liveness": existing.url_liveness,
        "best_match": existing.best_match.model_dump() if existing.best_match else None,
        "all_results": [m.model_dump() for m in existing.all_results],
        "databases_searched": list(existing.databases_searched),
        "scholar_url": existing.scholar_url,
        "google_url": existing.google_url,
    })

    return {"success": True}


class ScholarCandidate(BaseModel):
    title: str
    authors: list[str] = []
    year: int | None = None
    doi: str | None = None
    journal: str = ""
    url: str = ""
    apa_citation: str = ""
    scraped_truncated: bool = False
    cid: str = ""


class ScoreScholarRequest(BaseModel):
    pdf_id: str
    source_id: str
    source_text: str
    candidates: list[ScholarCandidate]
    # Full citation text used for parsing the source side. When the user edits
    # a card's textbox, the swapped text lives in the renderer's verifyTexts
    # store — it never makes it back into the on-disk sources cache. Without
    # this field, score_scholar would re-parse the original PDF text from the
    # sources cache and emit chip tags that disagree with the main verify run.
    full_source_text: str | None = None


@router.post("/verify/score-scholar")
async def score_scholar(request: ScoreScholarRequest):
    """Score Google Scholar candidates against a source and merge into results."""
    from services.author_matcher import clean_scholar_authors
    from services.match_scorer import (
        classify_decision,
        determine_verification_status,
        score_match,
    )
    from services.ner_extractor import extract_fields_ner
    from services.settings_store import get_current_settings
    from services.source_extractor import extract_source_fields

    # request.source_text is the title-only search query used to hit Scholar.
    # SIRIS NER was trained on full citations and mislabels bare titles — it
    # thinks the leading capitalized words are authors. Prefer the renderer-
    # supplied full citation (which honours user edits in the textbox); fall
    # back to the on-disk sources cache when an older renderer doesn't send it.
    # The renderer sends the text shown in the card (already cleaned); the
    # cache fallback is raw and gets cleaned once by extract_source_fields.
    text_is_clean = bool(request.full_source_text)
    if request.full_source_text:
        full_source_text = request.full_source_text
    else:
        sources = await load_sources_for_pdf_async(request.pdf_id) or []
        source_rect = next((s for s in sources if s.id == request.source_id), None)
        full_source_text = source_rect.text if source_rect else request.source_text

    parsed = await extract_source_fields(full_source_text, already_clean=text_is_clean)

    scholar_matches: list[MatchResult] = []
    search_url = build_search_url("Google Scholar", request.source_text[:200])
    strong_match_enabled = bool(get_current_settings().strong_match_enabled)

    # Evaluate APA-enriched candidate(s) first so strong-match early exit can
    # short-circuit immediately on the richest candidate without scoring the rest.
    ordered_candidates = sorted(
        request.candidates,
        key=lambda c: 0 if c.apa_citation else 1,
    )

    for cand in ordered_candidates:
        # If we have an APA citation from Scholar's "Cite" dialog, run it
        # through the same NER extractor used on source sources. Scraped
        # Scholar fields truncate title/authors ("J Smith, A Jones…"); the
        # APA string contains the full metadata. Falling through to scraped
        # values preserves behaviour when enrichment fails (CAPTCHA on the
        # cite dialog, low-confidence NER output, etc.).
        title = cand.title
        authors = cand.authors
        year = cand.year
        doi = cand.doi
        journal = cand.journal or ""
        # Bibliographic extras only land when the APA "Cite" string is
        # present and NER hits its confidence floor — otherwise leave them
        # empty (matches the `journal = ""` fallback above).
        volume: str | None = None
        issue: str | None = None
        pages: str | None = None
        publisher = ""
        issn: list[str] = []
        isbn: list[str] = []
        if cand.apa_citation:
            ner = await extract_fields_ner(cand.apa_citation)
            if ner is not None and ner.parse_confidence >= LOW_PARSE_CONFIDENCE_THRESHOLD:
                if ner.title:
                    title = ner.title
                if ner.authors:
                    authors = ner.authors
                if ner.year:
                    year = ner.year
                if ner.doi:
                    doi = ner.doi
                if ner.journal:
                    journal = ner.journal
                if ner.volume:
                    volume = ner.volume
                if ner.issue:
                    issue = ner.issue
                if ner.pages:
                    pages = ner.pages
                if ner.publisher:
                    publisher = ner.publisher
                if ner.issn:
                    issn = ner.issn
                if ner.isbn:
                    isbn = ner.isbn

        match = score_match(parsed, {
            "title": title,
            "authors": clean_scholar_authors(authors),
            "year": year,
            "doi": doi,
            "url": cand.url,
            "journal": journal,
            "database": "Google Scholar",
            "search_url": search_url,
            "volume": volume,
            "issue": issue,
            "pages": pages,
            "publisher": publisher,
            "issn": issn,
            "isbn": isbn,
        })
        scholar_matches.append(match)
        if strong_match_enabled and match.score >= 1.0 and classify_decision(parsed, match) == "valid":
            break

    # Merge into existing results (hydrate from disk cache if needed)
    await _ensure_results_hydrated(request.pdf_id)
    existing = verify_results.get(request.pdf_id, {}).get(request.source_id)
    if existing is None:
        return {
            "updated": False,
            "best_match_changed": False,
            "candidates_count": len(request.candidates),
            "decision_tag": None,
            "previous_decision_tag": None,
            "result": None,
        }

    # Always record that Google Scholar was searched, even if it returned
    # nothing — users need to see the GS link under DATABASE RESULTS.
    if "Google Scholar" not in existing.databases_searched:
        existing.databases_searched.append("Google Scholar")

    previous_best = existing.best_match
    previous_decision = existing.decision_tag_override or existing.decision_tag
    if scholar_matches:
        # Keep only the best Scholar candidate, mirroring how every other
        # verifier returns a single MatchResult. Replace any prior Scholar
        # entries so re-runs (e.g. CAPTCHA retry) don't duplicate.
        best_scholar = max(scholar_matches, key=lambda m: m.raw_score)
        existing.all_results = [m for m in existing.all_results if m.database != "Google Scholar"]
        existing.all_results.append(best_scholar)
        existing.all_results.sort(key=lambda m: m.raw_score, reverse=True)
        existing.best_match = existing.all_results[0] if existing.all_results else None

    # Re-determine status/tags/decision only when best_match actually changed
    # so an empty or non-winning Scholar run does not clobber a manual override.
    best_match_changed = existing.best_match is not previous_best
    if best_match_changed:
        status, problem_tags = determine_verification_status(
            parsed, existing.best_match
        )
        decision_tag = classify_decision(parsed, existing.best_match)
        existing.status = status
        existing.problem_tags = problem_tags
        existing.decision_tag = decision_tag

    # Persist and broadcast
    settled = snapshot_settled(verify_results[request.pdf_id])
    if settled:
        await merge_into_verify_cache(request.pdf_id, settled)

    await manager.broadcast("verify_source_done", {
        "pdf_id": request.pdf_id,
        "source_id": request.source_id,
        "status": existing.status,
        "problem_tags": existing.problem_tags,
        "decision_tag": existing.decision_tag,
        "decision_tag_override": existing.decision_tag_override,
        "tag_overrides": existing.tag_overrides,
        "url_liveness": existing.url_liveness,
        "best_match": existing.best_match.model_dump() if existing.best_match else None,
        "all_results": [m.model_dump() for m in existing.all_results],
        "databases_searched": list(existing.databases_searched),
        "scholar_url": existing.scholar_url,
        "google_url": existing.google_url,
    })

    # Recalculate and broadcast PDF counts
    results = verify_results[request.pdf_id]
    high = sum(1 for r in results.values() if r.status == "high")
    medium = sum(1 for r in results.values() if r.status == "medium")
    low = sum(1 for r in results.values() if r.status == "low")

    await manager.broadcast("verify_pdf_updated", {
        "pdf_id": request.pdf_id,
        "high": high,
        "medium": medium,
        "low": low,
    })

    effective_decision = existing.decision_tag_override or existing.decision_tag
    return {
        "updated": best_match_changed,
        "best_match_changed": best_match_changed,
        "candidates_count": len(request.candidates),
        "decision_tag": effective_decision,
        "previous_decision_tag": previous_decision,
        "result": existing.model_dump(),
    }
