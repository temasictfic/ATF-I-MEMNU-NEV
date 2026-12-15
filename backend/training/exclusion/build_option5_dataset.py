"""Option 5: Deterministic regex pre-filter + `citeparse-32m-int8` structural cues.

1. Benchmarks Option 5A (High-precision regex pre-filter + current `citation-exclusion-int8`)
   across all 5 test suites (`kaynaklar_test`, `hard_negatives_test`, `unseen_inst_test`,
   `test`, and `app_cache_test` n=208).
2. Annotates all dataset splits (`train`, `validation`, `test`, `kaynaklar_test`,
   `unseen_inst_test`, `hard_negatives_test`, `app_cache_test`) with compact structural
   feature prefixes extracted by `citeparse-32m-int8`:
       [vol=1 iss=1 pg=1 cont=1 ed=0 pub=0 isbn=0 edn=0 doi=1 url=0] <text>
3. Saves the enriched dataset + zip bundle to
   `backend/training/exclusion/data/exclusion_v2_colab_bundle.zip` for Colab T4 bake-off
   (Option 3 `bekko-embedding-v1-a25m`, Option 1 `mmBERT-small`, Option 5B structural prefix,
   and Option 4 distillation).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
BACKEND_ROOT = REPO_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from backend.training.exclusion.evaluate_vs_sheet import (  # noqa: E402
    OnnxExclusionClassifier,
    apply_threshold,
    binary_metrics,
)
from backend.training.exclusion.schema import ID2LABEL, LABEL2ID  # noqa: E402
from backend.training.scripts.bench_citeparse import (  # noqa: E402
    CiteparseOnnxPipeline,
    DEFAULT_APP_CACHE_DIR,
    _map_db_doc_type,
    _pure_classification_report,
)

DATASET_DIR = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "dataset"
OUT_DIR = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "dataset_v2"
BUNDLE_ZIP = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "exclusion_v2_colab_bundle.zip"
CITEPARSE_INT8_DIR = REPO_ROOT / ".cache" / "citeparse-32m-int8"
CURRENT_EXCL_DIR = REPO_ROOT / "backend" / "models" / "citation-exclusion-int8"


# ---------------------------------------------------------------------------
# High-precision deterministic regex pre-filter (safe on hard_negatives!)
# Only fires on unmistakable structural identifiers, NOT ambiguous title words.
# ---------------------------------------------------------------------------

_PREPRINT_ID_RE = re.compile(
    r"(?:\barxiv\s*[:.]\s*\d{4}\.\d{4,5}|\b10\.48550/arxiv\b|"
    r"\b(?:arxiv\.org|biorxiv\.org|medrxiv\.org|chemrxiv\.org|ssrn\.com|researchsquare\.com)\b|"
    r"\b10\.1101/\d{4}\.\d{2}\.\d{2}\.\d+\b|"
    r"\b10\.2139/ssrn\.\d+\b|"
    r"\b(?:arxiv\s+preprint|biorxiv\s+preprint|medrxiv\s+preprint)\b)",
    re.IGNORECASE,
)

_PATENT_ID_RE = re.compile(
    r"(?:\b(?:u\.?s\.?\s*patent(?:\s+no\.?)?|european\s+patent|wipo\s+patent|tr\s+patent)\s*[a-z0-9\-/]{4,}|"
    r"\b(?:US|EP|WO|JP|CN|DE|KR)\s*\d{4,}[A-Z]?\d*\b(?=\s*(?:[.,;(\[]|\bpatent\b|\bA\d\b|\bB\d\b)))",
    re.IGNORECASE,
)


def regex_prefilter(text: str) -> str | None:
    """Return high-precision category if an unmistakable identifier is present, else None."""
    if _PREPRINT_ID_RE.search(text):
        return "preprint"
    if _PATENT_ID_RE.search(text):
        return "patent"
    return None


def extract_app_cache_typed(cache_dir: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not cache_dir.exists():
        return records
    for vf in sorted(cache_dir.glob("verify_*.json")):
        pdf_id = vf.stem.removeprefix("verify_")
        sf = cache_dir / f"{pdf_id}.json"
        if not sf.exists():
            continue
        sources = {s["id"]: s["text"] for s in json.loads(sf.read_text(encoding="utf-8")).get("sources", [])}
        vdata = json.loads(vf.read_text(encoding="utf-8"))
        for sid, entry in vdata.items():
            if sid not in sources or entry.get("status") != "high":
                continue
            best = next((r for r in entry.get("all_results", []) if r.get("best_match")), None)
            if not best and entry.get("all_results"):
                best = entry["all_results"][0]
            if not best:
                continue
            mapped = _map_db_doc_type(best.get("document_type"))
            if mapped:
                records.append({
                    "text": sources[sid],
                    "label": mapped,
                    "source": f"app_cache:{best.get('database', 'unknown')}",
                })
    return records


def structural_prefix(spans: list[dict[str, Any]]) -> str:
    labs = {s["entity_group"] for s in spans}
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


def eval_option5a_vs_baseline(
    excl_clf: OnnxExclusionClassifier,
    splits: dict[str, list[dict[str, Any]]],
) -> str:
    lines = [
        "## Option 5A: Deterministic Regex Pre-Filter + Current `citation-exclusion-int8`",
        "",
        "| Benchmark Split | System | Excl Prec | Excl Rec | Excl F1 | JFE | 8-Cls Acc | 8-Cls Macro-F1 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, recs in splits.items():
        texts = [r["text"] for r in recs]
        y_true = np.array([LABEL2ID[r["label"]] for r in recs], dtype=np.int64)

        probs = excl_clf.predict_proba(texts)
        base_cls, base_excl = apply_threshold(probs, excl_clf.default_threshold)

        opt5a_cls = base_cls.copy()
        opt5a_excl = base_excl.copy()
        regex_hits = 0
        for i, t in enumerate(texts):
            hit = regex_prefilter(t)
            if hit is not None:
                opt5a_cls[i] = LABEL2ID[hit]
                opt5a_excl[i] = 1
                regex_hits += 1

        for sys_name, p_cls, p_excl in [
            ("Current `citation-exclusion-int8`", base_cls, base_excl),
            (f"Option 5A (Regex [{regex_hits} hits] + Current)", opt5a_cls, opt5a_excl),
        ]:
            bm = binary_metrics(y_true, p_excl)
            jfe = f"{bm['journal_false_excl']:.1%}" if not np.isnan(bm["journal_false_excl"]) else "—"
            acc = float(np.mean(y_true == p_cls))
            present = sorted(set(y_true.tolist()) | set(p_cls.tolist()))
            mf1, _ = _pure_classification_report(y_true, p_cls, present, [ID2LABEL[i] for i in present])
            lines.append(
                f"| {name} | {sys_name} | {bm['precision']:.3f} | {bm['recall']:.3f} | {bm['f1']:.3f} | {jfe} | {acc:.3f} | {mf1:.3f} |"
            )
    return "\n".join(lines)


def main() -> int:
    t0 = time.perf_counter()
    print("Loading current exclusion classifier & citeparse-32m-int8...", flush=True)
    excl_clf = OnnxExclusionClassifier(CURRENT_EXCL_DIR)
    threads = min(4, max(1, (os.cpu_count() or 2) // 2))
    citeparse = CiteparseOnnxPipeline(CITEPARSE_INT8_DIR, threads=threads)

    # Load all splits
    split_files = [
        "train.jsonl",
        "validation.jsonl",
        "test.jsonl",
        "kaynaklar_test.jsonl",
        "unseen_inst_test.jsonl",
        "hard_negatives_test.jsonl",
    ]
    all_splits: dict[str, list[dict[str, Any]]] = {}
    for sf in split_files:
        p = DATASET_DIR / sf
        all_splits[sf.removesuffix(".jsonl")] = [
            json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
    all_splits["app_cache_test"] = extract_app_cache_typed(DEFAULT_APP_CACHE_DIR)
    print(
        "Loaded splits:",
        {k: len(v) for k, v in all_splits.items()},
        flush=True,
    )

    # 1. Immediate Option 5A benchmark
    eval_splits = {
        "kaynaklar_test (n=158)": all_splits["kaynaklar_test"],
        "hard_negatives_test (n=120)": all_splits["hard_negatives_test"],
        "unseen_inst_test (n=177)": all_splits["unseen_inst_test"],
        "test (n=1417)": all_splits["test"],
        f"app_cache_test (n={len(all_splits['app_cache_test'])})": all_splits["app_cache_test"],
    }
    print("\n" + eval_option5a_vs_baseline(excl_clf, eval_splits) + "\n", flush=True)

    # 2. Enrich all splits with citeparse-32m-int8 structural prefix + regex flag
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    total_rows = sum(len(v) for v in all_splits.values())
    done = 0
    t_ner = time.perf_counter()
    for split_name, recs in all_splits.items():
        out_path = OUT_DIR / f"{split_name}.jsonl"
        with out_path.open("w", encoding="utf-8") as f:
            for r in recs:
                txt = r["text"]
                spans = citeparse.predict_spans(txt)
                pref = structural_prefix(spans)
                rx = regex_prefilter(txt)
                enriched = {
                    "text": txt,
                    "text_struct": f"{pref} {txt}",
                    "label": r["label"],
                    "source": r.get("source", ""),
                    "regex_hit": rx,
                }
                f.write(json.dumps(enriched, ensure_ascii=False) + "\n")
                done += 1
                if done % 2000 == 0:
                    elapsed = time.perf_counter() - t_ner
                    print(f"  enriched {done}/{total_rows} ({done/elapsed:.0f} refs/s)...", flush=True)

    # 3. Pack zip bundle for Colab T4
    with zipfile.ZipFile(BUNDLE_ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in sorted(OUT_DIR.glob("*.jsonl")):
            zf.write(p, arcname=f"dataset_v2/{p.name}")

    print(
        f"\nSaved enriched dataset + bundle to {BUNDLE_ZIP} "
        f"({BUNDLE_ZIP.stat().st_size / (1024*1024):.2f} MB) in {time.perf_counter() - t0:.1f}s",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
