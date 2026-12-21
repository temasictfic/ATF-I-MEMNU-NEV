from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter
from models.settings import (
    EXCLUSION_CATEGORY_KEYS,
    AppSettings,
    normalize_exclusion_categories,
)
from pydantic import BaseModel
from scrapers.rate_limiter import rate_limiter
from services.settings_store import get_current_settings, save_settings_async

router = APIRouter()


@router.get("/settings")
async def get_settings():
    s = get_current_settings()
    return s.model_dump()


@router.put("/settings")
async def update_settings(patch: dict[str, Any]):
    """Apply a partial update for scalar fields.

    The body is a JSON object whose keys are AppSettings field names —
    the renderer sends only the fields that actually changed. Unknown keys
    and fields that fail per-field Pydantic validation are silently
    dropped, so a stale-renderer race or a model rename can't wipe
    unrelated fields.

    Two fields are handled specially:

    - ``databases`` is rejected here — use the granular /settings/databases/*
      endpoints, which apply per-row operations to the current on-disk
      list and so cannot lose user reordering on a stale-renderer save.
    - ``api_keys`` is merged into the existing dict rather than replacing
      it. This means a stale-renderer PATCH carrying only the one key the
      user just typed can't drop the others. Keys explicitly listed in
      the patch (including with empty-string values) override; keys
      missing from the patch are preserved.
    """
    previous = get_current_settings()

    updates: dict[str, Any] = {}
    for key, value in (patch or {}).items():
        if key == "databases":
            # Defence in depth — the renderer routes database edits to
            # the granular endpoints. Drop any here so a future caller
            # mistake can't replace the on-disk list.
            continue
        if key not in AppSettings.model_fields:
            continue
        try:
            validated = AppSettings.model_validate({key: value})
        except Exception:  # noqa: BLE001, S112
            continue
        coerced = getattr(validated, key)
        if key == "search_timeout":
            coerced = max(5, min(int(coerced), 300))
        elif key == "max_concurrent_apis":
            coerced = max(1, min(int(coerced), 50))
        elif key == "max_concurrent_sources_per_pdf":
            coerced = max(1, min(int(coerced), 20))
        elif key == "exclusion_year_before":
            coerced = max(1900, min(int(coerced), 2100))
        elif key == "exclusion_confidence_threshold":
            coerced = round(max(0.50, min(float(coerced), 0.95)), 2)
        updates[key] = coerced

    if "exclusion_categories" in updates:
        incoming_cats = updates["exclusion_categories"] or {}
        merged_cats = normalize_exclusion_categories(previous.exclusion_categories)
        if "proceedings_article" not in incoming_cats and "conference" in incoming_cats:
            merged_cats["proceedings_article"] = bool(incoming_cats["conference"])
        if "book" not in incoming_cats and "book_chapter" in incoming_cats:
            merged_cats["book"] = bool(incoming_cats["book_chapter"])
        for k in EXCLUSION_CATEGORY_KEYS:
            if k in incoming_cats:
                merged_cats[k] = bool(incoming_cats[k])
        updates["exclusion_categories"] = merged_cats

    if "api_keys" in updates:
        # Per-key merge: existing keys not listed in the patch survive,
        # listed keys take the incoming value (empty string clears).
        incoming_keys = updates["api_keys"] or {}
        updates["api_keys"] = {**previous.api_keys, **incoming_keys}

    if not updates:
        return previous.model_dump()

    new_settings = previous.model_copy(update=updates)

    # OpenAIRE cache invalidation and rate-limiter unparking when credentials
    # or tiers change so users don't stay locked out behind an old anon/free park.
    if "api_keys" in updates:
        old_keys = previous.api_keys
        new_keys = new_settings.api_keys
        try:
            if old_keys.get("openaire", "") != new_keys.get("openaire", ""):
                from services.openaire_token_manager import invalidate_cache

                invalidate_cache()
                if (new_keys.get("openaire", "") or "").strip():
                    rate_limiter.unpark("api.openaire.eu")
            if old_keys.get("semantic_scholar", "") != new_keys.get("semantic_scholar", ""):
                if (new_keys.get("semantic_scholar", "") or "").strip():
                    rate_limiter.unpark("api.semanticscholar.org")
            if (
                old_keys.get("wos", "") != new_keys.get("wos", "")
                or old_keys.get("wos_tier", "") != new_keys.get("wos_tier", "")
            ):
                rate_limiter.unpark("api.clarivate.com")
            if old_keys.get("openalex", "") != new_keys.get("openalex", ""):
                if (new_keys.get("openalex", "") or "").strip():
                    rate_limiter.unpark("api.openalex.org")
                    rate_limiter.unpark("api.openalex.org:single")
            if old_keys.get("pubmed", "") != new_keys.get("pubmed", ""):
                if (new_keys.get("pubmed", "") or "").strip():
                    rate_limiter.unpark("eutils.ncbi.nlm.nih.gov")
            if old_keys.get("base", "") != new_keys.get("base", ""):
                if (new_keys.get("base", "") or "").strip():
                    rate_limiter.unpark("api.base-search.net")
        except Exception:  # noqa: BLE001, S110
            pass

    if "polite_pool_email" in updates:
        old_email = (previous.polite_pool_email or "").strip()
        new_email = (new_settings.polite_pool_email or "").strip()
        if old_email != new_email and new_email:
            try:
                rate_limiter.unpark("api.crossref.org")
                rate_limiter.unpark("api.openalex.org")
                rate_limiter.unpark("api.openalex.org:single")
                rate_limiter.unpark("eutils.ncbi.nlm.nih.gov")
            except Exception:  # noqa: BLE001, S110
                pass

    await save_settings_async(new_settings)
    return new_settings.model_dump()


# ---------------------------------------------------------------------------
# Granular database endpoints. Each operation reads the current on-disk
# database list and applies a single, well-defined edit — never replaces
# the list wholesale. This lets a stale-renderer (one whose Zustand state
# is still the seed defaults because GET /settings hadn't yet resolved)
# safely toggle / reorder / add / remove a row without losing the user's
# real ordering or other rows.
# ---------------------------------------------------------------------------


class DatabaseToggleRequest(BaseModel):
    enabled: bool


class DatabaseReorderRequest(BaseModel):
    id: str
    # ``after_id`` is the id of the row that should sit immediately
    # before this one in the new order. ``None`` means place at the head
    # of the list. Using an id (not an index) keeps the operation
    # well-defined when the renderer's view of the list differs from
    # the backend's — e.g. after a stale render where rows were added
    # to the canonical list since the last GET.
    after_id: str | None = None


@router.put("/settings/databases/{db_id}")
async def update_database(db_id: str, req: DatabaseToggleRequest):
    previous = get_current_settings()
    dbs = list(previous.databases)
    for i, db in enumerate(dbs):
        if db.id == db_id:
            dbs[i] = db.model_copy(update={"enabled": req.enabled})
            new_settings = previous.model_copy(update={"databases": dbs})
            await save_settings_async(new_settings)
            return new_settings.model_dump()
    return previous.model_dump()


@router.post("/settings/databases/reorder")
async def reorder_database(req: DatabaseReorderRequest):
    previous = get_current_settings()
    dbs = list(previous.databases)
    moved_idx = next((i for i, db in enumerate(dbs) if db.id == req.id), -1)
    if moved_idx < 0:
        return previous.model_dump()
    moved = dbs.pop(moved_idx)
    if req.after_id is None:
        dbs.insert(0, moved)
    else:
        after_idx = next((i for i, db in enumerate(dbs) if db.id == req.after_id), -1)
        if after_idx < 0:
            # Anchor row no longer exists — append to keep the move
            # observable rather than silently no-op'ing.
            dbs.append(moved)
        else:
            dbs.insert(after_idx + 1, moved)
    new_settings = previous.model_copy(update={"databases": dbs})
    await save_settings_async(new_settings)
    return new_settings.model_dump()


@router.delete("/settings/databases/{db_id}")
async def remove_database(db_id: str):
    previous = get_current_settings()
    new_dbs = [d for d in previous.databases if d.id != db_id]
    if len(new_dbs) == len(previous.databases):
        return previous.model_dump()
    new_settings = previous.model_copy(update={"databases": new_dbs})
    await save_settings_async(new_settings)
    return new_settings.model_dump()


class OpenaireValidateRequest(BaseModel):
    refresh_token: str


@router.post("/settings/openaire/validate")
async def validate_openaire_token(payload: OpenaireValidateRequest):
    """Exchange the pasted refresh token against OpenAIRE and persist on success.

    This is the primary entry point for the "Connect" button. Keeping the
    refresh-token exchange on the server side means the renderer never has
    to deal with OpenAIRE's CORS stance, and validation + persistence are
    one atomic step: if the exchange fails, nothing is saved.
    """
    token = (payload.refresh_token or "").strip()
    if not token:
        return {"valid": False, "error": "Token is empty."}

    from services.openaire_token_manager import exchange_refresh_token, seed_token_cache

    try:
        data = await exchange_refresh_token(token)
    except RuntimeError as exc:
        return {"valid": False, "error": str(exc)}

    rotated = data.get("refresh_token")
    effective_token = rotated.strip() if isinstance(rotated, str) and rotated.strip() else token

    current = get_current_settings()
    updated_keys = dict(current.api_keys)
    updated_keys["openaire"] = effective_token
    updated = current.model_copy(update={
        "api_keys": updated_keys,
        "openaire_token_saved_at": datetime.now(timezone.utc).date().isoformat(),
    })
    await save_settings_async(updated)
    await seed_token_cache(effective_token, data)
    rate_limiter.unpark("api.openaire.eu")

    return {"valid": True, "settings": updated.model_dump()}


@router.get("/settings/openaire/status")
async def get_openaire_status():
    """Expose the most recent refresh-token exchange outcome.

    Lets the Settings page surface silent mid-run auth failures (expired
    token, OpenAIRE brownout, etc.) that would otherwise go unnoticed —
    the verifier falls back to anonymous, so rates quietly tank without a
    visible error anywhere.
    """
    from services.openaire_token_manager import get_runtime_status

    return get_runtime_status()


@router.post("/settings/openaire/disconnect")
async def disconnect_openaire():
    """Clear the stored OpenAIRE refresh token and reset its saved-at date."""
    from services.openaire_token_manager import invalidate_cache

    current = get_current_settings()
    updated_keys = {k: v for k, v in current.api_keys.items() if k != "openaire"}
    updated = current.model_copy(update={
        "api_keys": updated_keys,
        "openaire_token_saved_at": "",
    })
    invalidate_cache()
    await save_settings_async(updated)
    return updated.model_dump()
