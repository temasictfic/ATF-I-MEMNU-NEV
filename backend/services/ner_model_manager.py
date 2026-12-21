"""Singleton manager for the bundled citation-parser NER model.

Loads the quantized INT8 ONNX citation-parser model (`hedwigai/citeparse-32m`,
ModernBERT-32M QUInt8) at startup using ONNX Runtime (`CPUExecutionProvider`)
and `tokenizers` (`CompiledTokenizer`) directly — no transformers, no optimum,
no torch. The resulting pipeline object is callable with raw text and returns
a list of entity dicts matching HuggingFace's "simple" aggregation output
(keys: entity_group, score, start, end).
"""

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from config import settings

logger = logging.getLogger(__name__)

_pipeline: Any | None = None
_pipeline_lock = asyncio.Lock()
_loading = False
_load_error: str | None = None
# Set to True once `preload_pipeline()` has finished its attempts (whether
# it succeeded or not). The `/api/ready` endpoint uses this to decide when
# the backend is safe to receive real traffic — we wait for preload to
# either populate the pipeline or commit to regex fallback.
_preload_complete = False
# Set once preload has given up. Without it every later extraction call
# retried loading the 125 MB model (and logged the same failure) when the
# model was missing or broken. Cleared by `reload_pipeline()`, which the
# desktop host calls after it finishes downloading the model.
_load_failed = False

# Cap token length at 512 so long bibliographic paragraphs stay fast on CPU
# and remain compatible with both ModernBERT (citeparse-32m) and legacy RoBERTa models.
_MAX_SEQ_LEN = 512
_CACHE_MAX_SIZE = 4096

# Dedicated executor for NER inference. ONNX Runtime's `session.run()` is
# thread-safe and narrow ModernBERT layers (hidden_size=384) scale far better
# with data-parallel `bs=1` CPU workers (`intra_op_num_threads=1`) than with
# intra-op threading or padded batches.
_inference_executor: concurrent.futures.ThreadPoolExecutor | None = None


def get_inference_worker_count() -> int:
    """Return the data-parallel CPU worker count for `intra_op=1, bs=1` runs."""
    return min(16, max(2, (os.cpu_count() or 4) // 2))


def get_inference_executor() -> concurrent.futures.ThreadPoolExecutor:
    """Return the dedicated multi-worker executor for CPU NER inference."""
    global _inference_executor
    if _inference_executor is None:
        _inference_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=get_inference_worker_count(),
            thread_name_prefix="ner-inference",
        )
    return _inference_executor


def is_model_ready() -> bool:
    return _pipeline is not None


def is_loading() -> bool:
    return _loading


def get_load_error() -> str | None:
    return _load_error


def is_preload_complete() -> bool:
    """True once `preload_pipeline()` has finished trying.

    Use this (not `is_model_ready()`) for readiness probes — it returns
    True both when preload succeeded and when it gave up and committed
    to the regex fallback.
    """
    return _preload_complete


def _softmax(x, np=None):
    if np is None:
        import numpy as np

    x_max = np.max(x, axis=-1, keepdims=True)
    e = np.exp(x - x_max)
    return e / np.sum(e, axis=-1, keepdims=True)


def _merge_multibyte_labels(labels: list[str]) -> str:
    """Resolve BIO labels across BPE sub-tokens of a single UTF-8 character.

    Byte-level BPE splits multi-byte characters (such as Turkish ``İ``, ``Ş``,
    ``Ç``, ``Ğ``) across 2+ tokens, and models typically predict ``B-*`` on the
    leading byte token and ``I-*`` on trailing byte(s). Prefer the first ``B-*``
    tag, then the first non-``O`` tag, else ``"O"``.
    """
    for lbl in labels:
        if lbl.startswith("B-"):
            return lbl
    for lbl in labels:
        if lbl != "O":
            return lbl
    return "O"


def _find_case_insensitive_span(
    text: str, piece: str, start_cursor: int, search_end: int
) -> tuple[int, int] | None:
    """Locate ``piece`` case-insensitively in ``text[start_cursor:search_end]``.

    Operates only on the bounded window and preserves exact ``text`` offsets
    even when casefolding changes string length (e.g. Turkish ``İ`` → ``i\\u0307``).
    """
    piece_cf = piece.casefold()
    if not piece_cf:
        return None
    window = text[start_cursor:search_end]
    window_cf = window.casefold()
    if len(window_cf) == len(window):
        rel = window_cf.find(piece_cf)
        if rel == -1:
            return None
        return start_cursor + rel, start_cursor + rel + len(piece_cf)

    cf_parts: list[str] = []
    cf_to_orig: list[int] = []
    for offset, ch in enumerate(window):
        folded = ch.casefold()
        cf_parts.append(folded)
        orig_idx = start_cursor + offset
        cf_to_orig.extend([orig_idx] * len(folded))
    folded_window = "".join(cf_parts)
    rel = folded_window.find(piece_cf)
    if rel == -1:
        return None
    end_cf = rel + len(piece_cf)
    return cf_to_orig[rel], cf_to_orig[end_cf - 1] + 1


class NerPipeline:
    """Thin replacement for `transformers.pipeline("ner", aggregation_strategy="simple")`.

    Callable with a single string. Returns a list of entity dicts with the
    same shape HF emits: ``{"entity_group", "score", "start", "end"}``.

    Includes a thread-safe bounded LRU cache keyed on the exact input string so
    citations scanned during exclusion prefixing are served instantly during
    subsequent field extraction, verification, and Scholar scans.
    """

    def __init__(self, session, tokenizer, id2label: dict[int, str], *, cache_size: int = _CACHE_MAX_SIZE):
        import numpy as np

        self.session = session
        self.tokenizer = tokenizer
        self.id2label = id2label
        self._input_names = {i.name for i in session.get_inputs()}
        self._np = np
        self._special_ids = {
            int(tid)
            for tid, tok in tokenizer.added_tokens.items()
            if getattr(tok, "special", False)
        }
        self._cache_max_size = max(0, int(cache_size))
        self._cache_lock = threading.Lock()
        self._cache: OrderedDict[str, tuple[dict[str, Any], ...]] = OrderedDict()

    def clear_cache(self) -> None:
        """Drop all cached NER span predictions."""
        with self._cache_lock:
            self._cache.clear()

    def get_cached(self, text: str) -> list[dict] | None:
        """Return cached entity spans for ``text`` if present, else ``None``."""
        if not self._cache_max_size or not text:
            return None
        with self._cache_lock:
            cached = self._cache.get(text)
            if cached is None:
                return None
            self._cache.move_to_end(text)
            return [dict(ent) for ent in cached]

    def __call__(self, text: str) -> list[dict]:
        if not text or not text.strip():
            return []

        if self._cache_max_size:
            with self._cache_lock:
                cached = self._cache.get(text)
                if cached is not None:
                    self._cache.move_to_end(text)
                    return [dict(ent) for ent in cached]

        np = self._np

        enc = self.tokenizer.encode(text)
        if not enc.ids:
            return []

        input_ids = np.from_dlpack(enc.ids_dlpack)[None, :]
        attention_mask = np.from_dlpack(enc.attention_mask_dlpack)[None, :]

        feeds: dict[str, Any] = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
        }
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = np.zeros_like(input_ids)

        logits = self.session.run(None, feeds)[0]  # [1, seq, num_labels]
        probs = _softmax(logits[0], np)  # [seq, num_labels]
        label_ids = np.argmax(probs, axis=-1)  # [seq]
        scores = probs[np.arange(len(label_ids)), label_ids]  # [seq]

        tokens = self._decode_token_spans(enc, label_ids, scores, text)
        result = _aggregate_simple(tokens, text=text)

        if self._cache_max_size:
            frozen = tuple(dict(ent) for ent in result)
            with self._cache_lock:
                self._cache[text] = frozen
                self._cache.move_to_end(text)
                while len(self._cache) > self._cache_max_size:
                    self._cache.popitem(last=False)

        return result

    def _decode_token_spans(
        self, enc: Any, label_ids: Any, scores: Any, text: str
    ) -> list[dict]:
        """Map per-token predictions back to character spans in ``text``."""
        tokens: list[dict] = []
        stream = self.tokenizer.decode_stream(skip_special_tokens=True)
        cursor = 0
        text_len = len(text)
        pending_labels: list[str] = []
        pending_scores: list[float] = []
        for tid, label_id, score in zip(enc.ids, label_ids, scores):
            tid_int = int(tid)
            if tid_int in self._special_ids:
                continue
            label = self.id2label[int(label_id)]
            score_f = float(score)
            piece = stream.step(tid_int)
            if not piece:
                pending_labels.append(label)
                pending_scores.append(score_f)
                continue

            if pending_labels:
                pending_labels.append(label)
                pending_scores.append(score_f)
                label = _merge_multibyte_labels(pending_labels)
                score_f = sum(pending_scores) / len(pending_scores)
                pending_labels.clear()
                pending_scores.clear()

            if text.startswith(piece, cursor):
                start = cursor
                end = cursor + len(piece)
                cursor = end
            else:
                search_end = min(text_len, cursor + 16 + len(piece))
                idx = text.find(piece, cursor, search_end)
                if idx != -1:
                    start = idx
                    end = idx + len(piece)
                    cursor = end
                else:
                    matched = _find_case_insensitive_span(text, piece, cursor, search_end)
                    if matched is not None:
                        start, end = matched
                        cursor = end
                    else:
                        start = cursor
                        end = min(text_len, cursor + len(piece))
                        cursor = end
            if start < end:
                tokens.append({
                    "label": label,
                    "score": score_f,
                    "start": start,
                    "end": end,
                })
        return tokens


def _aggregate_simple(tokens: list[dict], text: str | None = None) -> list[dict]:
    """Merge consecutive BIO-labeled tokens into entity spans.

    Mirrors HuggingFace's ``aggregation_strategy="simple"`` plus citeparse's
    adjacent-whitespace span merger: consecutive tokens sharing the same entity
    type are merged on ``I-`` tags, or (when ``text`` is provided) when a
    repeated ``B-`` tag is separated by at most 2 whitespace characters.
    Entity score is the mean of member token probabilities.
    """
    groups: list[dict] = []
    current: dict | None = None

    for tok in tokens:
        label = tok["label"]
        if label == "O":
            if current is not None:
                groups.append(current)
                current = None
            continue

        if label.startswith(("B-", "I-")):
            prefix = label[0]
            entity_type = label[2:]
        else:
            prefix = ""
            entity_type = label

        same_type = current is not None and entity_type == current["_type"]
        can_merge = False
        if same_type and current is not None:
            if prefix != "B":
                can_merge = True
            elif text is not None:
                gap_len = tok["start"] - current["end"]
                if 0 <= gap_len <= 2 and not text[current["end"] : tok["start"]].strip():
                    can_merge = True

        if can_merge and current is not None:
            current["_scores"].append(tok["score"])
            current["end"] = tok["end"]
        else:
            if current is not None:
                groups.append(current)
            current = {
                "_type": entity_type,
                "_scores": [tok["score"]],
                "start": tok["start"],
                "end": tok["end"],
            }

    if current is not None:
        groups.append(current)

    return [
        {
            "entity_group": g["_type"],
            "score": sum(g["_scores"]) / len(g["_scores"]),
            "start": g["start"],
            "end": g["end"],
        }
        for g in groups
    ]


def _load_pipeline_sync() -> Any:
    """Load the bundled ONNX NER pipeline (blocking, call from executor)."""
    import onnxruntime as ort
    from tokenizers import Tokenizer, Truncation

    local_path = settings.ner_local_model_path
    if not local_path or not Path(local_path).exists():
        raise RuntimeError(
            f"Bundled NER model not found at {local_path!r}. "
            "Ensure the model is included in the application package."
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

    tokenizer_path = path / "tokenizer.json"
    if not tokenizer_path.exists():
        raise RuntimeError(f"tokenizer.json missing in {path}")
    raw_tokenizer = Tokenizer.from_file(str(tokenizer_path))
    raw_tokenizer.padding = None
    raw_tokenizer.truncation = Truncation(max_length=_MAX_SEQ_LEN)
    tokenizer = raw_tokenizer.compile()

    # Cap ORT's per-call threads to 1 so data-parallel workers calling
    # `session.run()` concurrently on CPU never contend on intra-op barriers.
    session_options = ort.SessionOptions()
    session_options.intra_op_num_threads = 1
    session_options.inter_op_num_threads = 1

    logger.info(
        "Loading ONNX NER model: %s (file=%s)",
        path, onnx_file.name,
    )
    session = ort.InferenceSession(
        str(onnx_file),
        sess_options=session_options,
        providers=["CPUExecutionProvider"],
    )
    logger.info(
        "ONNX NER pipeline loaded (provider=CPUExecutionProvider, workers=%d)",
        get_inference_worker_count(),
    )
    return NerPipeline(session, tokenizer, id2label)


def shutdown_inference_executor() -> None:
    """Drain the dedicated inference executor. Call from app shutdown."""
    global _inference_executor
    if _inference_executor is not None:
        _inference_executor.shutdown(wait=False, cancel_futures=True)
        _inference_executor = None


async def _load_pipeline_locked() -> Any | None:
    """Load the NER pipeline while ``_pipeline_lock`` is held."""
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
    except Exception as e:  # noqa: BLE001
        _load_error = str(e)
        logger.error("Failed to load NER pipeline: %s", e)
        return None
    finally:
        _loading = False


async def get_pipeline() -> Any | None:
    """Get the loaded NER pipeline, loading it on first call.

    Returns None if NER is disabled or the pipeline fails to load.
    """
    if not settings.ner_enabled:
        return None

    if _pipeline is not None:
        return _pipeline

    if _load_failed:
        return None

    async with _pipeline_lock:
        return await _load_pipeline_locked()


async def preload_pipeline() -> None:
    """Preload the NER model in the background so the first request is fast.

    Called during application startup. Failures are logged but do not
    prevent the app from starting — extraction falls back to regex.

    Retries once on failure with a short delay. This covers the first-
    launch-after-auto-update race where the installer hasn't yet flushed
    the 125 MB model file to disk. A single retry + 2 s pause is enough
    to clear that window without adding meaningful startup latency to a
    successful cold-start.
    """
    global _preload_complete, _load_error
    if not settings.ner_enabled:
        logger.info("NER disabled, skipping model preload")
        _preload_complete = True
        return

    if not settings.ner_local_model_path:
        logger.info("NER model path not configured yet; using regex fallback until loaded")
        _load_error = "NER model not downloaded yet"
        _mark_failed()
        _preload_complete = True
        return

    logger.info("Preloading NER model in background…")
    try:
        result = await get_pipeline()
        if result is not None:
            logger.info("NER model preloaded successfully")
            return

        first_error = _load_error
        logger.warning(
            "NER model preload failed (%s); retrying in 2 s…", first_error
        )
        await asyncio.sleep(2)

        result = await get_pipeline()
        if result is not None:
            logger.info("NER model preloaded successfully on retry")
        else:
            logger.warning(
                "NER model preload failed after retry (%s); committing to regex fallback",
                _load_error,
            )
            _mark_failed()
    finally:
        # Flip the readiness flag no matter what — /api/ready will now
        # return 200 and the main process can unblock the UI.
        _preload_complete = True


def _mark_failed() -> None:
    global _load_failed
    _load_failed = True


async def reload_pipeline(model_path: str | None = None) -> bool:
    """(Re)load the NER model, optionally from a new directory.

    Used by the desktop host once the one-time model download has finished
    (the model is no longer bundled with the app). Returns True when the
    pipeline is loaded afterwards.
    """
    global _pipeline, _load_failed, _load_error
    if not settings.ner_enabled:
        return False
    async with _pipeline_lock:
        if model_path:
            settings.ner_local_model_path = model_path
        _pipeline = None
        _load_failed = False
        _load_error = None
        result = await _load_pipeline_locked()
        if result is None:
            _mark_failed()
        return result is not None
