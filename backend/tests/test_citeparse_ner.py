"""Tests for `hedwigai/citeparse-32m` INT8 ONNX NER integration."""

from __future__ import annotations

from pathlib import Path

import pytest

from services.ner_extractor import _extract
from services.ner_model_manager import _aggregate_simple


def test_aggregate_simple_merges_adjacent_repeated_b_tags_for_citeparse() -> None:
    text = "Deep Learning 1287-1296"
    tokens = [
        {"label": "B-TITLE", "score": 0.90, "start": 0, "end": 4},
        {"label": "B-TITLE", "score": 0.80, "start": 5, "end": 13},
        {"label": "B-PAGES", "score": 0.95, "start": 14, "end": 18},
        {"label": "B-PAGES", "score": 0.95, "start": 18, "end": 23},
    ]
    merged = _aggregate_simple(tokens, text=text)
    assert len(merged) == 2
    assert merged[0]["entity_group"] == "TITLE"
    assert text[merged[0]["start"] : merged[0]["end"]] == "Deep Learning"
    assert merged[1]["entity_group"] == "PAGES"
    assert text[merged[1]["start"] : merged[1]["end"]] == "1287-1296"


def test_extract_maps_citeparse_labels_including_single_digit_vol_issue() -> None:
    raw = (
        'Arslan, H. ve Altıntaş, G. 2014. "Engellilerin Çalışma Yaşamına Katılımı", '
        "Çankırı Karatekin Üniversitesi SBE Dergisi, 5(2), 165–186."
    )

    def fake_citeparse(_text: str):
        return [
            {"entity_group": "AUTHOR", "score": 0.98, "start": 0, "end": 26},
            {"entity_group": "DATE", "score": 0.99, "start": 27, "end": 31},
            {"entity_group": "TITLE", "score": 0.97, "start": 33, "end": 73},
            {"entity_group": "CONTAINER", "score": 0.96, "start": 75, "end": 117},
            {"entity_group": "VOLUME", "score": 0.92, "start": 119, "end": 120},
            {"entity_group": "ISSUE", "score": 0.91, "start": 121, "end": 122},
            {"entity_group": "PAGES", "score": 0.95, "start": 125, "end": 132},
        ]

    parsed = _extract(fake_citeparse, raw)
    assert parsed.authors == ["Arslan, H", "Altıntaş, G"]
    assert parsed.year == 2014
    assert parsed.title == "Engellilerin Çalışma Yaşamına Katılımı"
    assert parsed.journal == "Çankırı Karatekin Üniversitesi SBE Dergisi"
    assert parsed.volume == "5"
    assert parsed.issue == "2"
    assert parsed.pages == "165-186"
    assert parsed.extraction_method == "ner"


def test_live_citeparse_int8_onnx_pipeline_smoke() -> None:
    model_dir = Path(__file__).resolve().parents[1] / "models" / "citation-ner-int8"
    if not (model_dir / "model_quantized.onnx").exists():
        pytest.skip("model_quantized.onnx not present locally")

    from config import settings
    from services.ner_model_manager import _load_pipeline_sync

    orig_path = settings.ner_local_model_path
    try:
        settings.ner_local_model_path = str(model_dir)
        pipe = _load_pipeline_sync()
    finally:
        settings.ner_local_model_path = orig_path

    raw = (
        'F. Ni, Z. Xu, M. Liu, M. Zhang, and S. Li, "Towards clinically applicable '
        'automated mandibular canal segmentation on CBCT," J. Dent., vol. 144, no. 22, '
        "p. 104931, 2024, doi: 10.1016/j.jdent.2024.104931."
    )
    parsed = _extract(pipe, raw)
    assert "mandibular canal segmentation" in parsed.title.lower()
    assert len(parsed.authors) >= 4
    assert parsed.year == 2024
    assert parsed.journal and "dent" in parsed.journal.lower()
    assert parsed.volume == "144"
    assert parsed.issue == "22"
    assert parsed.pages == "104931"
    assert parsed.doi == "10.1016/j.jdent.2024.104931"
    assert parsed.parse_confidence >= 0.8


def test_ner_pipeline_lru_cache_hit_immutability_and_eviction() -> None:
    import numpy as np
    from services.ner_model_manager import NerPipeline

    class _FakeInput:
        name = "input_ids"

    class _FakeAddedToken:
        special = True

    class _FakeEnc:
        def __init__(self, text: str) -> None:
            self.ids = [101, 200, 102]
            self.ids_dlpack = np.array(self.ids, dtype=np.int64)
            self.attention_mask_dlpack = np.array([1, 1, 1], dtype=np.int64)
            self._text = text

    class _FakeDecodeStream:
        def __init__(self, text: str) -> None:
            self._text = text

        def step(self, tid: int) -> str | None:
            return self._text if tid == 200 else None

    class _FakeTokenizer:
        added_tokens = {101: _FakeAddedToken(), 102: _FakeAddedToken()}

        def __init__(self) -> None:
            self._last_text = ""

        def encode(self, text: str):
            self._last_text = text
            return _FakeEnc(text)

        def decode_stream(self, skip_special_tokens: bool = True):
            return _FakeDecodeStream(self._last_text)

    class _FakeSession:
        def __init__(self) -> None:
            self.calls = 0

        def get_inputs(self):
            return [_FakeInput()]

        def run(self, _outputs, _feeds):
            self.calls += 1
            # 3 tokens, 2 labels: token 1 strongly predicts label 1 (B-TITLE)
            logits = np.array([[[5.0, 0.0], [0.0, 5.0], [5.0, 0.0]]], dtype=np.float32)
            return [logits]

    sess = _FakeSession()
    pipe = NerPipeline(sess, _FakeTokenizer(), {0: "O", 1: "B-TITLE"}, cache_size=2)

    first = pipe("Alpha")
    assert sess.calls == 1
    assert first[0]["entity_group"] == "TITLE"

    # Mutating returned dicts must not corrupt the cache
    first[0]["entity_group"] = "MUTATED"
    second = pipe("Alpha")
    assert sess.calls == 1
    assert second[0]["entity_group"] == "TITLE"

    # Fill cache past capacity (2) -> "Alpha" should be evicted after "Beta" and "Gamma"
    pipe("Beta")
    pipe("Gamma")
    assert sess.calls == 3
    assert pipe.get_cached("Alpha") is None
    assert pipe.get_cached("Beta") is not None
    assert pipe.get_cached("Gamma") is not None

    # Evicted entry triggers fresh session.run
    pipe("Alpha")
    assert sess.calls == 4

    pipe.clear_cache()
    assert pipe.get_cached("Alpha") is None


def test_live_citeparse_concurrent_parity_and_cache() -> None:
    import concurrent.futures

    model_dir = Path(__file__).resolve().parents[1] / "models" / "citation-ner-int8"
    if not (model_dir / "model_quantized.onnx").exists():
        pytest.skip("model_quantized.onnx not present locally")

    from config import settings
    from services.ner_model_manager import _load_pipeline_sync

    orig_path = settings.ner_local_model_path
    try:
        settings.ner_local_model_path = str(model_dir)
        pipe = _load_pipeline_sync()
    finally:
        settings.ner_local_model_path = orig_path

    samples = [
        "Smith, J., & Doe, A. (2023). Deep learning in radiology. Nature Medicine, 29(4), 812-824.",
        "Hatcher, A. (2002). Algebraic Topology. Cambridge University Press.",
        'F. Ni, Z. Xu, and S. Li, "Mandibular canal segmentation," J. Dent., vol. 144, p. 104931, 2024.',
        "Kaya, M. (2024). Eğitim harcamaları. İktisat Dergisi, 11(2), 145-170.",
    ]

    # Sequential reference
    pipe.clear_cache()
    seq = [pipe(s) for s in samples]

    # Concurrent multi-threaded execution on fresh cache
    pipe.clear_cache()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        par = list(ex.map(pipe, samples))

    assert par == seq
    # All items should now be warm in cache
    for s, expected in zip(samples, seq):
        assert pipe.get_cached(s) == expected
