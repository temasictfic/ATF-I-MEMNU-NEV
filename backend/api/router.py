from config import settings as app_config
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from services.exclusion_model_manager import (
    is_exclusion_loading,
    is_exclusion_model_ready,
    is_exclusion_preload_complete,
)
from services.ner_model_manager import (
    get_load_error,
    is_loading,
    is_model_ready,
    is_preload_complete,
)

from api.exclusion import router as exclusion_router
from api.parsing import router as parsing_router
from api.settings import router as settings_router
from api.verification import router as verification_router
from api.websocket import router as ws_router

api_router = APIRouter()


@api_router.get("/health")
async def health():
    """Liveness probe: returns 200 as soon as uvicorn is serving.

    Use /api/ready to wait until the backend is fully initialized
    (NER preload resolved, either loaded or committed to regex).
    """
    return {"status": "ok", "version": "1.0.0"}


@api_router.get("/ready")
async def ready():
    """Readiness probe: 200 once preload_pipeline() has finished trying.

    Covers the window where the 125 MB ONNX model is still warming up.
    The desktop host reads the same state in-process; the endpoint stays
    for diagnostics and standalone (dev) runs.

    Returns 200 with a descriptive `ner` state field when preload is
    done, 503 while it is still loading. The caller can surface the
    state to the user.
    """
    excl_ready = (not app_config.exclusion_model_enabled) or is_exclusion_preload_complete()
    excl_state = (
        "disabled"
        if not app_config.exclusion_model_enabled
        else (
            "loaded"
            if is_exclusion_model_ready()
            else ("loading" if is_exclusion_loading() or not excl_ready else "unavailable")
        )
    )
    ner_ready = (not app_config.ner_enabled) or is_preload_complete()
    if ner_ready and excl_ready:
        if not app_config.ner_enabled:
            return {"status": "ready", "ner": "disabled", "exclusion_model": excl_state}
        if is_model_ready():
            return {"status": "ready", "ner": "loaded", "exclusion_model": excl_state}
        return {
            "status": "ready",
            "ner": "failed",
            "error": get_load_error() or "unknown",
            "exclusion_model": excl_state,
        }
    ner_state = (
        "disabled"
        if not app_config.ner_enabled
        else ("loaded" if is_model_ready() else ("loading" if is_loading() else "pending"))
    )
    return JSONResponse(
        status_code=503,
        content={
            "status": "initializing",
            "ner": ner_state,
            "exclusion_model": excl_state,
        },
    )


api_router.include_router(exclusion_router)
api_router.include_router(parsing_router)
api_router.include_router(verification_router)
api_router.include_router(settings_router)
api_router.include_router(ws_router)
