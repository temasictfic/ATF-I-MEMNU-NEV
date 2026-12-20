"""Endpoints for ML citation exclusion (reference-type) classification."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel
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
async def classify_exclusion(request: ClassifyExclusionRequest):
    """Batch-classify citation texts into reference-type categories + confidence.

    Returns ``{"ready": false, "predictions": {}}`` when the model is not yet
    loaded so the frontend can gracefully fall back to the legacy exclusion sheet.
    """
    ready, predictions = await classify_citation_texts(
        request.texts, already_clean=request.already_clean
    )
    return {"ready": ready, "predictions": predictions}
