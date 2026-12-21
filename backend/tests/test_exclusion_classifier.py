"""Tests for the lightweight INT8 ONNX citation-exclusion classifier, endpoints, and settings."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from config import settings as app_config
from fastapi.testclient import TestClient
from main import create_app
from services import exclusion_model_manager as emm

MODEL_DIR = Path(__file__).resolve().parents[1] / "models" / "citation-exclusion-int8"
HAS_LOCAL_MODEL = MODEL_DIR.exists() and any(MODEL_DIR.glob("*.onnx"))


def test_normalize_for_exclusion_strips_numbering_and_whitespace() -> None:
    raw = "[12]   Smith, J. (2022).Title.   Journal, 10(2), 1-15."
    norm = emm.normalize_for_exclusion(raw)
    assert norm == "Smith, J. (2022). Title. Journal, 10(2), 1-15."


def test_normalize_for_exclusion_already_clean_preserves_leading_number_dash() -> None:
    # Already sanitized text starting with "3-D" must not have "3-" stripped again
    cleaned = "3-D   printing in medicine.\nJournal of Bio, 2023."
    assert emm.normalize_for_exclusion(cleaned, already_clean=True) == (
        "3-D printing in medicine. Journal of Bio, 2023."
    )


def test_ner_prefix_failure_does_not_poison_prefixed_cache(monkeypatch) -> None:
    from services import ner_model_manager as nmm

    class _FakeExclPipeline:
        uses_citeparse_prefix = True

        def __init__(self) -> None:
            self.seen_inputs: list[str] = []

        def predict_one(self, text: str):
            self.seen_inputs.append(text)
            if text.startswith("["):
                return {"category": "journal_article", "confidence": 0.99}
            return {"category": "report_other", "confidence": 0.55}

        def predict_batch(self, texts: list[str]):
            return [self.predict_one(t) for t in texts]

    fail_ner = True

    def fake_ner(text: str):
        if fail_ner:
            raise RuntimeError("transient NER error")
        return [{"entity_group": "VOLUME", "score": 0.9, "start": 0, "end": 1}]

    fake_excl = _FakeExclPipeline()

    async def _get_excl():
        return fake_excl

    async def _get_ner():
        return fake_ner

    monkeypatch.setattr(emm, "get_exclusion_pipeline", _get_excl)
    monkeypatch.setattr(nmm, "get_pipeline", _get_ner)
    with emm._cache_lock:
        emm._prediction_cache.clear()

    sample = "Smith, J. (2023). Sample title. Journal, 12(1), 1-10."
    ready1, preds1 = asyncio.run(emm.classify_citation_texts({"k1": sample}))
    assert ready1 is True
    assert preds1["k1"]["category"] == "report_other"
    # Must NOT have cached under (True, norm)
    norm = emm.normalize_for_exclusion(sample)
    with emm._cache_lock:
        assert (True, norm) not in emm._prediction_cache
        assert (False, norm) in emm._prediction_cache

    # Once NER recovers, the next call must recompute with the prefix and cache under (True, norm)
    fail_ner = False
    ready2, preds2 = asyncio.run(emm.classify_citation_texts({"k1": sample}))
    assert ready2 is True
    assert preds2["k1"]["category"] == "journal_article"
    assert fake_excl.seen_inputs[-1].startswith("[vol=1 ")
    with emm._cache_lock:
        assert (True, norm) in emm._prediction_cache


def test_classify_graceful_fallback_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "exclusion_model_enabled", False)
    ready, preds = asyncio.run(emm.classify_citation_texts({"k1": "Smith (2022). Paper."}))
    assert ready is False
    assert preds == {}


@pytest.mark.skipif(not HAS_LOCAL_MODEL, reason="Local INT8 exclusion model not present")
def test_real_onnx_classifier_predictions_and_cache() -> None:
    ok = asyncio.run(emm.reload_exclusion_pipeline(str(MODEL_DIR)))
    assert ok is True
    assert emm.is_exclusion_model_ready() is True

    samples = {
        "journal": "Smith, J., & Doe, A. (2023). Deep learning in radiology. Nature Medicine, 29(4), 812-824. https://doi.org/10.1038/s41591-023-02210-x",
        "hard_neg_journal": "Kaya, M., & Yılmaz, A. (2024). OECD ülkelerinde eğitim harcamaları ve ekonomik büyüme ilişkisi. İktisat Politikası Araştırmaları Dergisi, 11(2), 145-170.",
        "proceedings_article": "Deng, J., Guo, J., Xue, N., & Zafeiriou, S. (2019). ArcFace: Additive Angular Margin Loss for Deep Face Recognition. In Proceedings of the IEEE/CVF Conference on Computer Vision and Pattern Recognition (CVPR) (pp. 4690-4699).",
        "book": "Hatcher, A. (2002). Algebraic Topology. Cambridge University Press.",
        "book_chapter": "BeMiller, J. N. (2010). Carbohydrate analysis. In S. S. Nielsen (Ed.), Food Analysis (pp. 147-177). Springer.",
        "dataset": "Krizhevsky, A. (2009). CIFAR-10 and CIFAR-100 datasets [Dataset]. Zenodo. https://doi.org/10.5281/zenodo.1234567",
        "thesis": "Demir, S. (2023). Derin öğrenme tabanlı tıbbi görüntü segmentasyonu [Doktora Tezi]. İstanbul Teknik Üniversitesi, Fen Bilimleri Enstitüsü.",
        "preprint": "Kellnhofer, P., Recasens, A., Stent, S., & Torralba, A. (2019). Gaze360: Physically Unconstrained Gaze Estimation in the Wild. arXiv preprint arXiv:1910.10088.",
        "patent": "Brown, M., & Lee, W. (2022). Adaptive beamforming antenna array (U.S. Patent 11,452,891). U.S. Patent and Trademark Office.",
        "unseen_tr_inst": "AFAD (2023). Türkiye Afet Risk Azaltma Planı (TARAP) Faaliyet Raporu. Ankara.",
        "unseen_intl_inst": "UNESCO (2023). Global Education Monitoring Report 2023: Technology in Education. Paris: UNESCO.",
    }

    ready, preds = asyncio.run(emm.classify_citation_texts(samples))
    assert ready is True
    assert set(preds.keys()) == set(samples.keys())

    assert preds["journal"]["category"] == "journal_article"
    assert preds["hard_neg_journal"]["category"] == "journal_article"
    assert preds["proceedings_article"]["category"] == "proceedings_article"
    assert preds["book"]["category"] == "book"
    assert preds["book_chapter"]["category"] == "book"
    assert preds["dataset"]["category"] == "dataset"
    assert preds["thesis"]["category"] == "thesis"
    assert preds["preprint"]["category"] == "preprint"
    assert preds["patent"]["category"] == "patent"
    assert preds["unseen_tr_inst"]["category"] == "report_other"
    assert preds["unseen_intl_inst"]["category"] == "report_other"

    for key, pred in preds.items():
        assert 0.0 <= pred["confidence"] <= 1.0, f"bad confidence for {key}: {pred}"

    # Second call should serve identical cached predictions
    ready2, preds2 = asyncio.run(emm.classify_citation_texts(samples))
    assert ready2 is True
    assert preds2 == preds

    # Data-parallel classification must match sequential single-item predictions exactly
    pipeline = emm._pipeline
    assert pipeline is not None
    for key, raw in samples.items():
        norm = emm.normalize_for_exclusion(raw)
        if pipeline.uses_citeparse_prefix:
            from services import ner_model_manager as nmm

            ner_pipe = asyncio.run(nmm.get_pipeline())
            if ner_pipe is not None:
                # Exclusion prefixing should have warmed the NER LRU cache for every citation
                cached_spans = ner_pipe.get_cached(norm)
                assert cached_spans is not None, f"NER cache not warmed for {key}"
                norm = f"{emm.build_citeparse_prefix(cached_spans)} {norm}"
        assert pipeline.predict_one(norm) == preds[key]


@pytest.mark.skipif(not HAS_LOCAL_MODEL, reason="Local INT8 exclusion model not present")
def test_exclusion_warms_ner_cache_for_extract_fields_ner(monkeypatch) -> None:
    from services import ner_extractor, ner_model_manager as nmm

    ner_dir = Path(__file__).resolve().parents[1] / "models" / "citation-ner-int8"
    if not (ner_dir / "model_quantized.onnx").exists():
        pytest.skip("Local INT8 NER model not present")

    async def _run():
        assert await nmm.reload_pipeline(str(ner_dir))
        assert await emm.reload_exclusion_pipeline(str(MODEL_DIR))
        ner_pipe = await nmm.get_pipeline()
        assert ner_pipe is not None

        raw = "Smith, J., & Doe, A. (2023). Deep learning in radiology. Nature Medicine, 29(4), 812-824."
        ready, _ = await emm.classify_citation_texts({"s1": raw})
        assert ready is True

        # Spy on session.run: extract_fields_ner must hit the warmed NER cache with 0 model runs
        orig_run = ner_pipe.session.run
        run_calls = 0

        def counting_run(*args, **kwargs):
            nonlocal run_calls
            run_calls += 1
            return orig_run(*args, **kwargs)

        monkeypatch.setattr(ner_pipe.session, "run", counting_run)
        parsed = await ner_extractor.extract_fields_ner(raw)
        assert parsed is not None
        assert "deep learning in radiology" in parsed.title.lower()
        assert run_calls == 0

    asyncio.run(_run())


def test_exclusion_api_and_settings_validation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(app_config, "output_dir", str(tmp_path))
    monkeypatch.setattr(app_config, "ner_enabled", False)
    from services import settings_store

    monkeypatch.setattr(settings_store, "_current_settings", None)

    app = create_app(token="test-token")
    headers = {"X-Atfi-Token": "test-token"}
    with TestClient(app, base_url="http://127.0.0.1") as client:
        st = client.get("/api/exclusion/status", headers=headers)
        assert st.status_code == 200
        body = st.json()
        assert "ready" in body
        assert "categories" in body
        assert "proceedings_article" in body["categories"]
        assert "dataset" in body["categories"]

        # Settings defaults & clamping
        s0 = client.get("/api/settings", headers=headers).json()
        assert s0["exclusion_enabled"] is True
        assert s0["exclusion_mode"] == "ml"
        assert s0["exclusion_year_before"] == 2001
        assert s0["exclusion_year_before_enabled"] is True
        assert s0["exclusion_non_doi_url_enabled"] is True
        assert s0["exclusion_categories"]["proceedings_article"] is True
        assert s0["exclusion_categories"]["dataset"] is True

        # Partial category patch + legacy key migration + out-of-range clamping + unknown category ignored
        s1 = client.put(
            "/api/settings",
            headers=headers,
            json={
                "exclusion_enabled": False,
                "exclusion_mode": "sheet",
                "exclusion_year_before": 1700,
                "exclusion_confidence_threshold": 0.99,
                "exclusion_categories": {
                    "proceedings_article": False,
                    "dataset": False,
                    "unknown_cat": False,
                },
                "exclusion_non_doi_url_enabled": False,
            },
        ).json()
        assert s1["exclusion_enabled"] is False
        assert s1["exclusion_mode"] == "sheet"
        assert s1["exclusion_year_before"] == 1900
        assert s1["exclusion_confidence_threshold"] == 0.95
        assert s1["exclusion_categories"]["proceedings_article"] is False
        assert s1["exclusion_categories"]["dataset"] is False
        assert s1["exclusion_categories"]["book"] is True
        assert "unknown_cat" not in s1["exclusion_categories"]
        assert s1["exclusion_non_doi_url_enabled"] is False

        # Legacy `conference` and `book_chapter` keys in a stale patch migrate cleanly
        s2 = client.put(
            "/api/settings",
            headers=headers,
            json={"exclusion_categories": {"conference": True, "book_chapter": False}},
        ).json()
        assert s2["exclusion_categories"]["proceedings_article"] is True
        assert s2["exclusion_categories"]["book"] is False
        assert "conference" not in s2["exclusion_categories"]
        assert "book_chapter" not in s2["exclusion_categories"]

        # Classify endpoint returns clean shape
        res = client.post(
            "/api/exclusion/classify",
            headers=headers,
            json={"texts": {"s1": "Smith, J. (2023). Sample. Nature, 615, 1-10."}},
        )
        assert res.status_code == 200
        cdata = res.json()
        assert "ready" in cdata and "predictions" in cdata


def test_ready_endpoint_waits_for_exclusion_preload(monkeypatch) -> None:
    from api import router as api_router_mod

    monkeypatch.setattr(app_config, "ner_enabled", False)
    monkeypatch.setattr(app_config, "exclusion_model_enabled", True)
    monkeypatch.setattr(api_router_mod, "is_exclusion_preload_complete", lambda: False)
    monkeypatch.setattr(api_router_mod, "is_exclusion_model_ready", lambda: False)
    monkeypatch.setattr(api_router_mod, "is_exclusion_loading", lambda: True)

    resp_loading = asyncio.run(api_router_mod.ready())
    assert getattr(resp_loading, "status_code", 200) == 503

    monkeypatch.setattr(api_router_mod, "is_exclusion_preload_complete", lambda: True)
    monkeypatch.setattr(api_router_mod, "is_exclusion_model_ready", lambda: True)
    monkeypatch.setattr(api_router_mod, "is_exclusion_loading", lambda: False)

    resp_ready = asyncio.run(api_router_mod.ready())
    assert resp_ready == {"status": "ready", "ner": "disabled", "exclusion_model": "loaded"}


def test_run_executor_batch_cancels_queued_futures_on_abort() -> None:
    import concurrent.futures
    import threading

    started = threading.Event()
    release = threading.Event()
    ran: list[int] = []

    def work(idx: int) -> int:
        if idx == 0:
            started.set()
            release.wait(5.0)
        ran.append(idx)
        return idx

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            task = asyncio.create_task(
                emm._run_executor_batch(loop, ex, work, [(i,) for i in range(10)])
            )
            await asyncio.to_thread(started.wait, 2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()

    try:
        asyncio.run(_run())
    finally:
        release.set()
    # Queued items 1..9 must have been cancelled before the single worker got to them.
    assert len(ran) <= 2


def test_ner_preload_empty_path_skips_retry_and_error(monkeypatch, caplog) -> None:
    import logging
    import time

    from services import ner_model_manager as nmm

    monkeypatch.setattr(app_config, "ner_enabled", True)
    monkeypatch.setattr(app_config, "ner_local_model_path", "")
    monkeypatch.setattr(nmm, "_pipeline", None)
    monkeypatch.setattr(nmm, "_load_failed", False)
    monkeypatch.setattr(nmm, "_preload_complete", False)
    monkeypatch.setattr(nmm, "_load_error", None)

    t0 = time.monotonic()
    with caplog.at_level(logging.ERROR, logger="services.ner_model_manager"):
        asyncio.run(nmm.preload_pipeline())
    elapsed = time.monotonic() - t0

    assert elapsed < 1.0
    assert nmm.is_preload_complete() is True
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
