"""Endpoints for ML citation exclusion (reference-type) classification."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from pydantic import BaseModel
from services.background_tasks import get_shutdown_event
from services.exclusion_model_manager import (
    classify_citation_texts,
    get_exclusion_model_info,
)

router = APIRouter()


class ClassifyExclusionRequest(BaseModel):
    # Map of caller-chosen key (e.g. normalized text hash or source_id) -> citation text
    texts: dict[str, str]
    # True when callers pass already-sanitized UI text (`verifyTexts`), so the
    # backend skips non-idempotent `strip_source_noise` (e.g. "3-D printing").
    already_clean: bool = False


@router.get("/exclusion/status")
async def get_exclusion_status():
    """Return readiness and metadata of the local INT8 exclusion classifier."""
    return get_exclusion_model_info()


@router.post("/exclusion/classify")
async def classify_exclusion(http_request: Request, request: ClassifyExclusionRequest):
    """Batch-classify citation texts into reference-type categories + confidence.

    Returns ``{"ready": false, "predictions": {}}`` when the model is not yet
    loaded so the frontend can gracefully fall back to the legacy exclusion sheet.
    Cancels queued ONNX work cleanly if the client disconnects or the server
    begins shutting down.
    """
    shutdown_ev = get_shutdown_event()
    if shutdown_ev.is_set():
        return {"ready": False, "predictions": {}}

    work = asyncio.create_task(
        classify_citation_texts(request.texts, already_clean=request.already_clean)
    )
    shutdown_wait = asyncio.create_task(shutdown_ev.wait())

    async def _watch_disconnect() -> None:
        while not work.done():
            if await http_request.is_disconnected():
                return
            await asyncio.sleep(0.15)

    disconnect_wait = asyncio.create_task(_watch_disconnect())
    try:
        done, _ = await asyncio.wait(
            {work, shutdown_wait, disconnect_wait},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work in done:
            ready, predictions = work.result()
            return {"ready": ready, "predictions": predictions}
        work.cancel()
        try:
            await work
        except asyncio.CancelledError:
            pass
        return {"ready": False, "predictions": {}}
    finally:
        for t in (shutdown_wait, disconnect_wait):
            if not t.done():
                t.cancel()
        await asyncio.gather(shutdown_wait, disconnect_wait, return_exceptions=True)
