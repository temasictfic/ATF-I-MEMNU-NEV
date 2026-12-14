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
