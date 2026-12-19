"""Build Exclusion v3 dataset for the new 8-class taxonomy:
  ("journal_article", "proceedings_article", "book", "dataset",
   "thesis", "patent", "preprint", "report_other")

Remaps:
  - `conference` -> `proceedings_article`
  - `book_chapter` -> `book`
  - `report_other` rows matching dataset/database cues -> `dataset`
  - Adds ~1,000 diverse multi-style EN + TR `dataset` citations (Zenodo, Figshare,
    Dryad, Dataverse, Mendeley Data, Kaggle, Hugging Face, UCI, PhysioNet, TÜİK
    Mikro Veri Seti, İBB Açık Veri, benchmark databases) + hard journal negatives
    whose titles discuss datasets.

Outputs:
  `backend/training/exclusion/data/exclusion_v3_new_schema_bundle.zip`
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
BACKEND_ROOT = REPO_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from backend.training.exclusion.build_option5_dataset import (  # noqa: E402
    CITEPARSE_INT8_DIR,
    structural_prefix,
)
from backend.training.exclusion.build_v2_distill_bundle import (  # noqa: E402
    _AUTHORS_EN,
    _AUTHORS_TR,
    _JOURNAL_VENUES,
    _JOURNAL_VENUES_TR,
    inject_pdf_noise,
)
from backend.training.scripts.bench_citeparse import CiteparseOnnxPipeline  # noqa: E402

NEW_LABELS = (
    "journal_article",
    "proceedings_article",
    "book",
    "dataset",
    "thesis",
    "patent",
    "preprint",
    "report_other",
)

V2_DISTILL_DIR = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "dataset_v2_distill"
OUT_DIR = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "dataset_v3_new_schema"
BUNDLE_ZIP = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "exclusion_v3_new_schema_bundle.zip"
SEED = 20261215

_DATASET_RE = re.compile(
    r"(?:\[data\s*set\]|\[dataset\]|\bzenodo\b|\bfigshare\b|\bdryad\b|\bdataverse\b|"
    r"\bmendeley\s+data\b|\bkaggle\b|\buci\s+machine\s+learning\s+repository\b|\bphysionet\b|"
    r"\bimage\s+database\b|\bveri\s+seti\b|\bmikro\s+veri\b|\baçık\s+veri\b|"
    r"10\.5281/zenodo\.|10\.6084/m9\.figshare\.|10\.5061/dryad\.|10\.7910/dvn/|10\.17632/)",
    re.IGNORECASE,
)


def remap_label(old_label: str, text: str) -> str:
    if old_label == "conference":
        return "proceedings_article"
    if old_label == "book_chapter":
        return "book"
    if old_label == "report_other" and _DATASET_RE.search(text):
        return "dataset"
    return old_label


_DS_TITLES_EN = [
    "Global Climate Surface Temperature Anomalies (1950-2024)",
    "Multilingual Academic Citation Corpus",
    "Annotated CBCT Dental Segmentation Scans",
    "High-Resolution Satellite Land Cover Imagery",
    "Clinical ICU Vital Signs Time-Series",
    "Iris Biometric Recognition Image Database",
    "EEG Motor Imagery Signal Recordings",
    "Urban Air Quality Sensor Measurements",
    "Protein-Ligand Binding Affinity Measurements",
    "Solar Irradiance Hourly Meteorological Observations",
    "Turkish-English Parallel Legal Corpus",
    "Synthetic Financial Fraud Transaction Logs",
]

_DS_TITLES_TR = [
    "Türkiye Hanehalkı İşgücü Araştırması Mikro Veri Seti",
    "İstanbul Toplu Taşıma Günlük Yolcu Sayıları Açık Veri Seti",
    "Türkçe Akademik Metin Sınıflandırma Veri Seti",
    "Türkiye İller Bazında Hava Kalitesi Ölçüm Verileri",
    "Gıda Güvenliği Mikrobiyolojik Analiz Veri Tabanı",
    "Kentsel Hareketlilik ve Trafik Yoğunluğu Veri Seti",
    "Sağlık İstatistikleri Yıllığı Açık Veri Seti",
    "Tarımsal Üretim ve İklim Gözlem Veri Tabanı",
]

_DS_REPOS_EN = [
    ("Zenodo", "https://doi.org/10.5281/zenodo.{id}"),
    ("figshare", "https://doi.org/10.6084/m9.figshare.{id}.v{v}"),
    ("Dryad Digital Repository", "https://doi.org/10.5061/dryad.{id}"),
    ("Harvard Dataverse", "https://doi.org/10.7910/DVN/{id}"),
    ("Mendeley Data", "https://doi.org/10.17632/{id}.1"),
    ("OSF", "https://doi.org/10.17605/OSF.IO/{id}"),
    ("UCI Machine Learning Repository", "https://archive.ics.uci.edu/dataset/{id}"),
    ("Kaggle", "https://www.kaggle.com/datasets/research/{id}"),
    ("Hugging Face Datasets", "https://huggingface.co/datasets/org/{id}"),
    ("PhysioNet", "https://doi.org/10.13026/{id}"),
]

_DS_REPOS_TR = [
    ("TÜİK", "https://data.tuik.gov.tr/"),
    ("APERTA Türkiye Açık Arşivi", "https://doi.org/10.48623/aperta.{id}"),
    ("İBB Açık Veri Portalı", "https://data.ibb.gov.tr/dataset/{id}"),
    ("T.C. Sağlık Bakanlığı Açık Veri Portalı", "https://veri.saglik.gov.tr/"),
    ("TÜBİTAK ULAKBİM Açık Veri", "https://aperta.ulakbim.gov.tr/record/{id}"),
]


def generate_dataset_examples(n: int, rng: random.Random) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for _ in range(n):
        yr = rng.randint(2012, 2025)
        ver = rng.randint(1, 5)
        rid = str(rng.randint(1000000, 9999999))
        if rng.random() < 0.72:
            au = rng.choice(_AUTHORS_EN)
            ti = rng.choice(_DS_TITLES_EN)
            repo, url_tpl = rng.choice(_DS_REPOS_EN)
            url = url_tpl.format(id=rid, v=ver)
            style = rng.randint(0, 4)
            if style == 0:
                txt = f"{au} ({yr}). {ti} (Version {ver}.0) [Data set]. {repo}. {url}"
            elif style == 1:
                txt = f'{au}. {yr}. "{ti}" [Dataset]. {repo}. {url}'
            elif style == 2:
                txt = f"{au} ({yr}). {ti} (v{ver}.{rng.randint(0,9)}). {repo}. {url}"
            elif style == 3:
                txt = f'{au}, "{ti} Dataset," {repo}, {yr}. Available: {url}'
            else:
                txt = f"{au} ({yr}). {ti}. Dataset, {repo}."
        else:
            au = rng.choice(_AUTHORS_TR)
            ti = rng.choice(_DS_TITLES_TR)
            repo, url_tpl = rng.choice(_DS_REPOS_TR)
            url = url_tpl.format(id=rid, v=ver)
            style = rng.randint(0, 2)
            if style == 0:
                txt = f"{au} ({yr}). {ti} [Veri seti]. {repo}. {url}"
            elif style == 1:
                txt = f"{repo}. ({yr}). {ti} (Sürüm {ver}.0). {url}"
            else:
                txt = f'{au} {yr}. "{ti}". {repo} Veri Seti. {url}'
        out.append({"text": inject_pdf_noise(txt, rng), "label": "dataset", "source": "synth_v3_dataset"})
    return out


def generate_dataset_hard_negatives(n: int, rng: random.Random) -> list[dict[str, str]]:
    """Journal articles whose TITLES talk about datasets/databases (must stay `journal_article`!)."""
    out: list[dict[str, str]] = []
    for _ in range(n):
        yr = rng.randint(2015, 2025)
        vol = rng.randint(1, 90)
        iss = rng.randint(1, 12)
        p1 = rng.randint(1, 800)
        p2 = p1 + rng.randint(6, 25)
        if rng.random() < 0.70:
            au = rng.choice(_AUTHORS_EN)
            jn = rng.choice(_JOURNAL_VENUES)
            ti = rng.choice([
                "A benchmark dataset for clinical named entity recognition",
                "Evaluating bias in public Kaggle and Zenodo datasets",
                "Constructing a large-scale medical image database for deep learning",
                "Open data repositories and dataset citation practices in biomedicine",
            ])
            txt = f"{au} ({yr}). {ti}. {jn}, {vol}({iss}), {p1}-{p2}."
        else:
            au = rng.choice(_AUTHORS_TR)
            jn = rng.choice(_JOURNAL_VENUES_TR)
            ti = rng.choice([
                "Açık veri setlerinin akademik araştırmalarda kullanım analizi",
                "TÜİK mikro veri seti ile bölgesel istihdam analizi",
                "Derin öğrenme için Türkçe görüntü veri tabanı oluşturulması",
            ])
            txt = f'{au} {yr}. "{ti}", {jn}, {vol}({iss}), {p1}-{p2}.'
        out.append({"text": inject_pdf_noise(txt, rng), "label": "journal_article", "source": "synth_v3_ds_hard_neg"})
    return out


def main() -> int:
    t0 = time.perf_counter()
    rng = random.Random(SEED)
    threads = min(4, max(1, (os.cpu_count() or 2) // 2))
    citeparse = CiteparseOnnxPipeline(CITEPARSE_INT8_DIR, threads=threads)

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Generate new `dataset` + hard-neg splits (disjoint across train/val/test)
    ds_train = generate_dataset_examples(1000, rng) + generate_dataset_hard_negatives(250, rng)
    ds_val = generate_dataset_examples(120, rng) + generate_dataset_hard_negatives(30, rng)
    ds_test = generate_dataset_examples(120, rng) + generate_dataset_hard_negatives(30, rng)

    def enrich(recs: list[dict[str, str]]) -> list[dict[str, Any]]:
        out = []
        for r in recs:
            pref = structural_prefix(citeparse.predict_spans(r["text"]))
            out.append({
                "text": r["text"],
                "text_struct": f"{pref} {r['text']}",
                "label": r["label"],
                "source": r["source"],
            })
        return out

    e_ds_train = enrich(ds_train)
    e_ds_val = enrich(ds_val)
    e_ds_test = enrich(ds_test)

    # 2. Remap all existing v2 splits to the new 8-class schema
    extra_by_split = {
        "train_v2": e_ds_train,
        "validation": e_ds_val,
        "test": e_ds_test,
    }
    for sname in ("train_v2", "validation", "test", "kaynaklar_test", "unseen_inst_test", "hard_negatives_test", "app_cache_test", "unlabeled_real"):
        in_p = V2_DISTILL_DIR / f"{sname}.jsonl"
        recs = [json.loads(l) for l in in_p.open(encoding="utf-8") if l.strip()]
        remapped = []
        for r in recs:
            nr = dict(r)
            if sname != "unlabeled_real":
                nr["label"] = remap_label(r["label"], r["text"])
            remapped.append(nr)
        if sname in extra_by_split:
            remapped.extend(extra_by_split[sname])
            rng.shuffle(remapped)

        out_name = "train_v3.jsonl" if sname == "train_v2" else f"{sname}.jsonl"
        with (OUT_DIR / out_name).open("w", encoding="utf-8") as f:
            for r in remapped:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        cnt = Counter(r["label"] for r in remapped)
        print(f"  {out_name:28s}: {len(remapped):5d} rows | {dict(sorted(cnt.items()))}", flush=True)

    with zipfile.ZipFile(BUNDLE_ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in sorted(OUT_DIR.glob("*.jsonl")):
            zf.write(p, arcname=f"dataset_v3_new_schema/{p.name}")

    print(
        f"\nSaved {BUNDLE_ZIP} ({BUNDLE_ZIP.stat().st_size / (1024*1024):.2f} MB) in {time.perf_counter()-t0:.1f}s",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
