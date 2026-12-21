"""Singleton manager for the lightweight INT8 ONNX citation-exclusion classifier.

Loads the vocab-pruned, distilled `hotchpotch/bekko-embedding-v1-a25m` (MIT)
INT8 ONNX model (or compatible ModernBERT/BERT ONNX classifier) using ONNX
Runtime + `tokenizers` + `numpy` directly — no torch, no transformers, no
optimum.

Classifies raw citation strings into 8 reference-type categories:
  0: journal_article      (verifiable peer-reviewed journal article)
  1: proceedings_article  (conference proceeding / symposium / workshop)
  2: book                 (monograph / textbook / edited volume / book chapter)
  3: dataset              (research dataset / repository record)
  4: thesis               (Master's / PhD / specialty dissertation)
  5: patent               (US / EP / WO / TR patent)
  6: preprint             (arXiv / bioRxiv / medRxiv / SSRN / etc.)
  7: report_other         (government/IGO report, standard, software, web)

When `config.json` sets `exclusion_uses_citeparse_prefix: true`, the manager
prepends compact structural presence flags extracted by `citeparse-32m-int8`
(`[vol=... iss=... pg=... cont=... ed=... pub=... isbn=... edn=... doi=... url=...]`)
whenever the NER pipeline is loaded, gracefully falling back to unprefixed text
if NER is unavailable.

Optimizations for desktop responsiveness:
  - Data-parallel CPU execution: `intra_op_num_threads=1` with `bs=1` across a
    bounded worker pool eliminates both intra-op barrier contention on narrow
    ModernBERT layers and batch padding / cross-sequence quantization drift.
  - Bounded in-memory LRU cache (4,096 entries) makes repeated lookups instant
    when switching PDFs or toggling settings.
  - Graceful degradation: when the model isn't present or fails to load,
    `classify_texts` returns `None` and the frontend falls back seamlessly to
    the legacy exclusion sheet.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from config import settings
from utils.text_cleaning import normalize_citation_spacing, strip_source_noise

logger = logging.getLogger(__name__)

EXCLUSION_CATEGORIES: tuple[str, ...] = (
    "journal_article",
    "proceedings_article",
    "book",
    "dataset",
    "thesis",
    "patent",
    "preprint",
    "report_other",
)

_MAX_SEQ_LEN = 256
_CACHE_MAX_SIZE = 4096
_WHITESPACE_RE = re.compile(r"\s+")

_pipeline: ExclusionClassifierPipeline | None = None
_pipeline_lock = asyncio.Lock()
_loading = False
_load_error: str | None = None
_preload_complete = False
_load_failed = False

_inference_executor: concurrent.futures.ThreadPoolExecutor | None = None
_cache_lock = threading.Lock()
_prediction_cache: OrderedDict[tuple[bool, str], dict[str, Any]] = OrderedDict()


def build_citeparse_prefix(spans: list[dict[str, Any]]) -> str:
    """Format compact structural presence cues from `citeparse-32m-int8` NER spans."""
    labs = {s.get("entity_group") for s in spans}
    flags = [
        f"vol={int('VOLUME' in labs)}",
        f"iss={int('ISSUE' in labs)}",
        f"pg={int('PAGES' in labs)}",
        f"cont={int('CONTAINER' in labs)}",
        f"ed={int('EDITOR' in labs)}",
        f"pub={int('PUBLISHER' in labs)}",
        f"isbn={int('ISBN' in labs)}",
        f"edn={int('EDITION' in labs)}",
        f"doi={int('DOI' in labs)}",
        f"url={int('URL' in labs)}",
    ]
    return "[" + " ".join(flags) + "]"


def normalize_for_exclusion(text: str, *, already_clean: bool = False) -> str:
    """Apply the exact same cleaning used during training.

    When ``already_clean`` is True (caller already ran ``strip_source_noise``
    once, e.g. UI ``verifyTexts``), skip ``strip_source_noise`` so non-idempotent
    leading-number patterns (like ``"3-D printing"``) are never stripped twice.
    """
    cleaned = (text or "") if already_clean else strip_source_noise(text or "")
    cleaned = normalize_citation_spacing(cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def get_exclusion_worker_count() -> int:
    """Return the data-parallel CPU worker count for `intra_op=1, bs=1` runs."""
    return min(16, max(2, (os.cpu_count() or 4) // 2))


def get_exclusion_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _inference_executor
    if _inference_executor is None:
        _inference_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=get_exclusion_worker_count(),
            thread_name_prefix="exclusion-inference",
        )
    return _inference_executor


def shutdown_exclusion_executor() -> None:
    global _inference_executor
    if _inference_executor is not None:
        _inference_executor.shutdown(wait=False, cancel_futures=True)
        _inference_executor = None


def is_exclusion_model_ready() -> bool:
    return _pipeline is not None


def is_exclusion_loading() -> bool:
    return _loading


def get_exclusion_load_error() -> str | None:
    return _load_error


def is_exclusion_preload_complete() -> bool:
    return _preload_complete


def get_exclusion_model_info() -> dict[str, Any]:
    pending_preload = (
        settings.exclusion_model_enabled
        and bool(settings.exclusion_local_model_path)
        and _pipeline is None
        and not _load_failed
        and not _preload_complete
    )
    return {
        "ready": _pipeline is not None,
        "loading": _loading or pending_preload,
        "error": _load_error,
        "categories": list(EXCLUSION_CATEGORIES),
        "default_threshold": _pipeline.default_threshold if _pipeline else 0.70,
        "temperature": _pipeline.temperature if _pipeline else 1.0,
    }


def _softmax(x, np=None):
    if np is None:
        import numpy as np

    x_max = np.max(x, axis=-1, keepdims=True)
    e = np.exp(x - x_max)
    return e / np.sum(e, axis=-1, keepdims=True)


class ExclusionClassifierPipeline:
    """Pure ONNX Runtime + tokenizers sequence classification pipeline."""

    def __init__(
        self,
        session: Any,
        tokenizer: Any,
        id2label: dict[int, str],
        *,
        temperature: float = 1.0,
        default_threshold: float = 0.70,
        uses_citeparse_prefix: bool = False,
    ) -> None:
        import numpy as np

        self.session = session
        self.tokenizer = tokenizer
        self.id2label = id2label
        self.temperature = max(0.05, float(temperature))
        self.default_threshold = float(default_threshold)
        self.uses_citeparse_prefix = bool(uses_citeparse_prefix)
        self._input_names = {i.name for i in session.get_inputs()}
        self._np = np

    def predict_one(self, normalized_text: str) -> dict[str, Any]:
        """Classify a single normalized citation string at `bs=1` (zero padding)."""
        if not normalized_text:
            return {"category": "journal_article", "confidence": 0.0}

        np = self._np
        enc = self.tokenizer.encode(normalized_text)
        if not enc.ids:
            return {"category": "journal_article", "confidence": 0.0}

        input_ids = np.from_dlpack(enc.ids_dlpack)[None, :]
        attention_mask = np.from_dlpack(enc.attention_mask_dlpack)[None, :]

        feeds: dict[str, Any] = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
        }
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = np.zeros_like(input_ids)

        logits = self.session.run(None, feeds)[0][0]  # [num_labels]
        probs = _softmax(logits / self.temperature, np)
        pred_id = int(np.argmax(probs))
        conf = float(probs[pred_id])
        return {
            "category": self.id2label.get(pred_id, "journal_article"),
            "confidence": round(conf, 4),
        }

    def predict_batch(self, normalized_texts: list[str]) -> list[dict[str, Any]]:
        """Classify a list of normalized citation strings at `bs=1` (zero padding)."""
        return [self.predict_one(t) for t in normalized_texts]


def _load_pipeline_sync() -> ExclusionClassifierPipeline:
    import onnxruntime as ort
    from tokenizers import Tokenizer, Truncation

    local_path = settings.exclusion_local_model_path
    if not local_path or not Path(local_path).exists():
        raise RuntimeError(
            f"Exclusion classifier model not found at {local_path!r}."
        )

    path = Path(local_path)
    onnx_files = sorted(path.glob("*.onnx"))
    if not onnx_files:
        raise RuntimeError(f"No .onnx files found in {path}")
    onnx_file = onnx_files[0]

    config_path = path / "config.json"
    if not config_path.exists():
        raise RuntimeError(f"config.json missing in {path}")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    id2label_raw = config.get("id2label") or {}
    id2label = {int(k): v for k, v in id2label_raw.items()}
    if not id2label:
        raise RuntimeError(f"config.json has no id2label mapping in {path}")

    temperature = float(config.get("exclusion_temperature", 1.0))
    default_threshold = float(config.get("exclusion_default_threshold", 0.70))
    uses_citeparse_prefix = bool(config.get("exclusion_uses_citeparse_prefix", False))

    tokenizer_path = path / "tokenizer.json"
    if not tokenizer_path.exists():
        raise RuntimeError(f"tokenizer.json missing in {path}")
    raw_tokenizer = Tokenizer.from_file(str(tokenizer_path))
    # Disable any padding baked into tokenizer.json so `encode()` is zero-pad.
    raw_tokenizer.padding = None
    raw_tokenizer.truncation = Truncation(max_length=_MAX_SEQ_LEN)
    tokenizer = raw_tokenizer.compile()

    # Narrow ModernBERT layers (hidden=384) scale much better with data-parallel
    # `bs=1` CPU workers (`intra_op=1`) than with intra-op threading + padded batches.
    session_options = ort.SessionOptions()
    session_options.intra_op_num_threads = 1
    session_options.inter_op_num_threads = 1

    logger.info(
        "Loading ONNX exclusion classifier: %s (file=%s)",
        path,
        onnx_file.name,
    )
    session = ort.InferenceSession(
        str(onnx_file),
        sess_options=session_options,
        providers=["CPUExecutionProvider"],
    )
    logger.info(
        "ONNX exclusion classifier loaded (provider=CPUExecutionProvider, workers=%d, T=%.3f, threshold=%.2f, prefix=%s)",
        get_exclusion_worker_count(),
        temperature,
        default_threshold,
        uses_citeparse_prefix,
    )
    return ExclusionClassifierPipeline(
        session,
        tokenizer,
        id2label,
        temperature=temperature,
        default_threshold=default_threshold,
        uses_citeparse_prefix=uses_citeparse_prefix,
    )


async def _load_pipeline_locked() -> ExclusionClassifierPipeline | None:
    global _pipeline, _loading, _load_error
    if _pipeline is not None:
        return _pipeline
    if _load_failed:
        return None

    _loading = True
    _load_error = None
    try:
        loop = asyncio.get_running_loop()
        _pipeline = await loop.run_in_executor(None, _load_pipeline_sync)
        return _pipeline
    except Exception as exc:  # noqa: BLE001
        _load_error = str(exc)
        logger.warning("Exclusion classifier unavailable (%s); falling back to sheet mode", exc)
        return None
    finally:
        _loading = False


async def get_exclusion_pipeline() -> ExclusionClassifierPipeline | None:
    if not settings.exclusion_model_enabled:
        return None
    if _pipeline is not None:
        return _pipeline
    if _load_failed:
        return None
    async with _pipeline_lock:
        return await _load_pipeline_locked()


async def preload_exclusion_pipeline() -> None:
    global _preload_complete, _load_failed
    if not settings.exclusion_model_enabled:
        logger.info("Exclusion classifier disabled, skipping preload")
        _preload_complete = True
        return

    try:
        res = await get_exclusion_pipeline()
        if res is None:
            _load_failed = True
    finally:
        _preload_complete = True


async def reload_exclusion_pipeline(model_path: str | None = None) -> bool:
    """Hot-reload the exclusion classifier after background download."""
    global _pipeline, _load_failed, _load_error
    if not settings.exclusion_model_enabled:
        return False
    async with _pipeline_lock:
        if model_path:
            settings.exclusion_local_model_path = model_path
        _pipeline = None
        _load_failed = False
        _load_error = None
        with _cache_lock:
            _prediction_cache.clear()
        res = await _load_pipeline_locked()
        if res is None:
            _load_failed = True
        return res is not None


_T = TypeVar("_T")


async def _run_executor_batch(
    loop: asyncio.AbstractEventLoop,
    executor: concurrent.futures.ThreadPoolExecutor,
    fn: Callable[..., _T],
    args_list: list[tuple[Any, ...]],
) -> list[_T]:
    """Run ``fn(*args)`` across ``executor`` and cancel queued futures on abort.

    Using ``executor.submit`` + ``asyncio.wrap_future`` lets us cancel any
    queued ``concurrent.futures.Future`` that has not yet started when the
    request disconnects or the app shuts down, avoiding wasted CPU and 5 s
    uvicorn graceful-shutdown timeouts.
    """
    cf_futures = [executor.submit(fn, *args) for args in args_list]
    aio_futures = [asyncio.wrap_future(f, loop=loop) for f in cf_futures]
    try:
        return list(await asyncio.gather(*aio_futures))
    except BaseException:
        for cf in cf_futures:
            cf.cancel()
        for af in aio_futures:
            if not af.done():
                af.cancel()
        raise


def _prepend_one_citeparse_prefix(ner_pipeline: Any, text: str) -> tuple[bool, str]:
    try:
        spans = ner_pipeline(text)
        return True, f"{build_citeparse_prefix(spans)} {text}"
    except Exception:  # noqa: BLE001
        return False, text


async def _prepend_citeparse_prefixes_async(
    loop: asyncio.AbstractEventLoop,
    ner_pipeline: Any,
    texts: list[str],
) -> list[tuple[bool, str]]:
    """Build citeparse structural prefixes in parallel across CPU NER workers.

    Uses LPT (longest-first) scheduling so long citations start immediately and
    don't create tail stragglers, and serves already-cached NER spans inline.
    Returns ``(did_prefix, model_input)`` per item so transient NER errors
    never poison the prefixed prediction cache.
    """
    from services import ner_model_manager

    out: list[tuple[bool, str]] = [(False, text) for text in texts]
    get_cached = getattr(ner_pipeline, "get_cached", None)
    uncached: list[tuple[int, str]] = []

    for idx, text in enumerate(texts):
        if callable(get_cached):
            cached_spans = get_cached(text)
            if cached_spans is not None:
                out[idx] = (True, f"{build_citeparse_prefix(cached_spans)} {text}")
                continue
        uncached.append((idx, text))

    if not uncached:
        return out

    # Longest-first (LPT) dispatch minimizes straggler tail latency across workers
    uncached.sort(key=lambda pair: -len(pair[1]))
    ner_executor = ner_model_manager.get_inference_executor()
    prefixed = await _run_executor_batch(
        loop,
        ner_executor,
        _prepend_one_citeparse_prefix,
        [(ner_pipeline, txt) for _, txt in uncached],
    )
    for (idx, _), val in zip(uncached, prefixed):
        out[idx] = val
    return out


async def _predict_exclusion_async(
    loop: asyncio.AbstractEventLoop,
    pipeline: ExclusionClassifierPipeline,
    model_inputs: list[str],
) -> list[dict[str, Any]]:
    """Run exclusion classification using data-parallel `bs=1` workers on CPU."""
    executor = get_exclusion_executor()
    if len(model_inputs) <= 1:
        res = await _run_executor_batch(
            loop, executor, pipeline.predict_batch, [(model_inputs,)]
        )
        return res[0]

    indexed = sorted(enumerate(model_inputs), key=lambda pair: -len(pair[1]))
    ordered_preds = await _run_executor_batch(
        loop,
        executor,
        pipeline.predict_one,
        [(txt,) for _, txt in indexed],
    )
    preds: list[dict[str, Any]] = [
        {"category": "journal_article", "confidence": 0.0}
    ] * len(model_inputs)
    for (idx, _), pred in zip(indexed, ordered_preds):
        preds[idx] = pred
    return preds


async def classify_citation_texts(
    keyed_texts: dict[str, str],
    *,
    already_clean: bool = False,
) -> tuple[bool, dict[str, dict[str, Any]]]:
    """Classify a dict of `{key: raw_text}` using LRU cache + batched ONNX inference.

    Returns `(ready, predictions_by_key)`. If the model is unavailable,
    returns `(False, {})`.
    """
    pipeline = await get_exclusion_pipeline()
    if pipeline is None:
        return False, {}

    if not keyed_texts:
        return True, {}

    ner_pipeline = None
    if pipeline.uses_citeparse_prefix:
        try:
            from services import ner_model_manager

            ner_pipeline = await ner_model_manager.get_pipeline()
        except Exception:  # noqa: BLE001
            ner_pipeline = None
    use_prefix = ner_pipeline is not None

    # Normalize & check cache
    normalized_by_key: dict[str, str] = {}
    unique_missing: list[str] = []
    seen_missing: set[str] = set()
    hits: dict[str, dict[str, Any]] = {}

    with _cache_lock:
        for k, raw in keyed_texts.items():
            norm = normalize_for_exclusion(raw, already_clean=already_clean)
            normalized_by_key[k] = norm
            if not norm:
                hits[k] = {"category": "journal_article", "confidence": 0.0}
                continue
            cache_key = (use_prefix, norm)
            cached = _prediction_cache.get(cache_key)
            if cached is not None:
                _prediction_cache.move_to_end(cache_key)
                hits[k] = cached
            elif norm not in seen_missing:
                seen_missing.add(norm)
                unique_missing.append(norm)

    computed: dict[str, dict[str, Any]] = {}
    if unique_missing:
        loop = asyncio.get_running_loop()
        if use_prefix and ner_pipeline is not None:
            prefix_results = await _prepend_citeparse_prefixes_async(
                loop, ner_pipeline, unique_missing
            )
            did_prefixes = [flag for flag, _ in prefix_results]
            model_inputs = [txt for _, txt in prefix_results]
        else:
            did_prefixes = [False] * len(unique_missing)
            model_inputs = unique_missing
        preds = await _predict_exclusion_async(loop, pipeline, model_inputs)
        with _cache_lock:
            for norm, did_prefix, pred in zip(unique_missing, did_prefixes, preds):
                computed[norm] = pred
                cache_key = (did_prefix, norm)
                _prediction_cache[cache_key] = pred
                _prediction_cache.move_to_end(cache_key)
                while len(_prediction_cache) > _CACHE_MAX_SIZE:
                    _prediction_cache.popitem(last=False)

    out: dict[str, dict[str, Any]] = {}
    for k, norm in normalized_by_key.items():
        if k in hits:
            out[k] = hits[k]
        else:
            out[k] = computed.get(norm, {"category": "journal_article", "confidence": 0.0})

    return True, out
