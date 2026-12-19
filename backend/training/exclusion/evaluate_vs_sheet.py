"""Head-to-head benchmark: Legacy `exclusion-list.tsv` vs TF-IDF baseline vs Pruned E5-small INT8 ONNX.

Evaluates all three systems on:
  1. Held-out real PDF citations (`kaynaklar_test.jsonl`, zero PDF overlap with train)
  2. Unseen Turkish & International Institutions/Standards/Software (`unseen_inst_test.jsonl`)
  3. Hard Journal-Article Negatives (`hard_negatives_test.jsonl`, titles containing sheet words)
  4. Full combined stratified test split (`test.jsonl`)

Measures:
  - Per-class Precision / Recall / F1 and Macro-F1
  - Binary Exclude-vs-Verify Precision / Recall / F1
  - Journal-Article False-Exclusion Rate across confidence thresholds (0.50 .. 0.90)
  - Concrete ML-vs-Sheet diff tables (sheet misses caught by ML, sheet false positives fixed by ML)
  - CPU latency (single-item p50/p95 + batch-50 total), peak RSS, and disk footprint

Writes a timestamped markdown report to `backend/training/exclusion/reports/eval_<timestamp>.md`.

Usage:
    python -m backend.training.exclusion.evaluate_vs_sheet
"""

from __future__ import annotations

import argparse
import json
import pickle
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

try:
    from backend.training.exclusion.schema import (
        DEFAULT_CONFIDENCE_THRESHOLD,
        ID2LABEL,
        LABEL2ID,
        MAX_SEQ_LENGTH,
    )
except ModuleNotFoundError:
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from backend.training.exclusion.schema import (
        DEFAULT_CONFIDENCE_THRESHOLD,
        ID2LABEL,
        LABEL2ID,
        MAX_SEQ_LENGTH,
    )

DEFAULT_DATASET_DIR = Path("backend/training/exclusion/data/dataset")
DEFAULT_INT8_DIR = Path("backend/training/exclusion/models/exclusion-clf-int8")
DEFAULT_TFIDF_PKL = Path("backend/training/exclusion/models/tfidf-baseline.pkl")
DEFAULT_SHEET_TSV = Path("exclusion-list.tsv")
DEFAULT_REPORTS_DIR = Path("backend/training/exclusion/reports")


# ---------------------------------------------------------------------------
# Faithful re-implementation of frontend `exclusion-list.ts` word matching
# ---------------------------------------------------------------------------


def fold_exclusion_text(text: str) -> str:
    """Mirror `foldExclusionText` from `frontend/src/lib/utils/exclusion-list.ts`."""
    return text.lower().replace("\u0307", "").replace("ı", "i")


def parse_sheet_words(tsv_path: Path) -> list[tuple[str, str]]:
    """Extract only word/phrase exclusion rules from `exclusion-list.tsv` (no @directives/domains)."""
    words: list[tuple[str, str]] = []
    for raw in tsv_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            word, reason = [p.strip() for p in line.split("\t", 1)]
        else:
            word, reason = line, ""
        if not word or word.startswith("@"):
            continue
        if not reason and "." in word and " " not in word:
            # Bare domain allowlist entry (e.g. nature.com)
            continue
        words.append((fold_exclusion_text(word), reason or word))
    return words


def predict_sheet_binary(texts: list[str], sheet_words: list[tuple[str, str]]) -> tuple[np.ndarray, list[str]]:
    """Return binary excluded mask (1=excluded, 0=keep) and matched reason per citation."""
    excluded = np.zeros(len(texts), dtype=np.int64)
    reasons: list[str] = []
    for i, t in enumerate(texts):
        folded = fold_exclusion_text(t)
        matched = ""
        for w, reason in sheet_words:
            if w and w in folded:
                excluded[i] = 1
                matched = f"{w} -> {reason}"
                break
        reasons.append(matched)
    return excluded, reasons


# ---------------------------------------------------------------------------
# Production-identical ONNX INT8 classifier wrapper
# ---------------------------------------------------------------------------


def _softmax(x: np.ndarray) -> np.ndarray:
    x_max = np.max(x, axis=-1, keepdims=True)
    e = np.exp(x - x_max)
    return e / np.sum(e, axis=-1, keepdims=True)


class OnnxExclusionClassifier:
    def __init__(self, model_dir: Path):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        cfg = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
        self.id2label = {int(k): v for k, v in cfg["id2label"].items()}
        self.pad_id = int(cfg.get("pad_token_id", 1))
        self.temperature = float(cfg.get("exclusion_temperature", 1.0))
        self.default_threshold = float(cfg.get("exclusion_default_threshold", DEFAULT_CONFIDENCE_THRESHOLD))

        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=MAX_SEQ_LENGTH)
        self.tokenizer.enable_padding(pad_id=self.pad_id, pad_token="<pad>")

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(model_dir / "model_quantized.onnx"),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self._input_names = {i.name for i in self.session.get_inputs()}

    def predict_proba(self, texts: list[str], batch_size: int = 32) -> np.ndarray:
        chunks = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            encs = self.tokenizer.encode_batch(batch)
            input_ids = np.array([e.ids for e in encs], dtype=np.int64)
            attention_mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
            feeds = {"input_ids": input_ids, "attention_mask": attention_mask}
            if "token_type_ids" in self._input_names:
                feeds["token_type_ids"] = np.zeros_like(input_ids)
            logits = self.session.run(None, feeds)[0]
            probs = _softmax(logits / self.temperature)
            chunks.append(probs)
        return np.concatenate(chunks, axis=0)


# ---------------------------------------------------------------------------
# Metrics helpers
# ---------------------------------------------------------------------------


def binary_metrics(y_true_cls: np.ndarray, pred_excl: np.ndarray) -> dict[str, float]:
    """Compute binary Exclude (class != 0) vs Verify (class == 0) metrics."""
    y_excl = (y_true_cls != 0).astype(np.int64)
    tp = int(np.sum((y_excl == 1) & (pred_excl == 1)))
    fp = int(np.sum((y_excl == 0) & (pred_excl == 1)))
    fn = int(np.sum((y_excl == 1) & (pred_excl == 0)))
    tn = int(np.sum((y_excl == 0) & (pred_excl == 0)))

    prec = tp / max(1, tp + fp)
    rec = tp / max(1, tp + fn)
    f1 = 2 * prec * rec / max(1e-12, prec + rec)
    acc = (tp + tn) / max(1, len(y_excl))
    # Key safety metric: fraction of TRUE journal articles wrongly excluded
    j_total = tp * 0 + (tn + fp)
    j_false_excl = fp / max(1, j_total) if j_total > 0 else float("nan")
    return {
        "precision": prec,
        "recall": rec,
        "f1": f1,
        "accuracy": acc,
        "journal_false_excl": j_false_excl,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
    }


def apply_threshold(probs: np.ndarray, threshold: float) -> tuple[np.ndarray, np.ndarray]:
    """Return (pred_cls, pred_excl_binary) applying confidence floor for exclusion."""
    pred_cls = np.argmax(probs, axis=-1)
    conf = probs[np.arange(len(pred_cls)), pred_cls]
    pred_excl = ((pred_cls != 0) & (conf >= threshold)).astype(np.int64)
    return pred_cls, pred_excl


def load_split(path: Path) -> tuple[list[str], np.ndarray]:
    recs = [json.loads(l) for l in path.open("r", encoding="utf-8") if l.strip()]
    texts = [r["text"] for r in recs]
    labels = np.array([LABEL2ID[r["label"]] for r in recs], dtype=np.int64)
    return texts, labels


def bench_latency_and_memory(clf: OnnxExclusionClassifier, texts: list[str]) -> dict[str, float]:
    import psutil

    proc = psutil.Process()
    # Warmup
    _ = clf.predict_proba(texts[:10], batch_size=10)

    # Single-citation latency (100 items)
    sample = (texts * 5)[:100]
    single_ms = []
    for t in sample:
        t0 = time.perf_counter()
        clf.predict_proba([t], batch_size=1)
        single_ms.append((time.perf_counter() - t0) * 1000.0)

    # Batch-50 PDF latency (5 runs)
    batch50 = (texts * 5)[:50]
    b50_ms = []
    for _ in range(5):
        t0 = time.perf_counter()
        clf.predict_proba(batch50, batch_size=32)
        b50_ms.append((time.perf_counter() - t0) * 1000.0)

    rss_mb = proc.memory_info().rss / (1024 * 1024)
    return {
        "single_p50_ms": float(np.percentile(single_ms, 50)),
        "single_p95_ms": float(np.percentile(single_ms, 95)),
        "batch50_mean_ms": float(np.mean(b50_ms)),
        "rss_mb": float(rss_mb),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, default=DEFAULT_DATASET_DIR)
    parser.add_argument("--int8-dir", type=Path, default=DEFAULT_INT8_DIR)
    parser.add_argument("--tfidf-pkl", type=Path, default=DEFAULT_TFIDF_PKL)
    parser.add_argument("--sheet-tsv", type=Path, default=DEFAULT_SHEET_TSV)
    parser.add_argument("--reports-dir", type=Path, default=DEFAULT_REPORTS_DIR)
    args = parser.parse_args()

    from sklearn.metrics import classification_report, f1_score

    sheet_words = parse_sheet_words(args.sheet_tsv)
    clf = OnnxExclusionClassifier(args.int8_dir)
    with args.tfidf_pkl.open("rb") as f:
        tfidf_pipe = pickle.load(f)

    splits = {
        "kaynaklar_test (Real PDFs, held-out)": args.dataset_dir / "kaynaklar_test.jsonl",
        "unseen_inst_test (Unseen TR/Intl Orgs & Standards)": args.dataset_dir / "unseen_inst_test.jsonl",
        "hard_negatives_test (Journal Articles w/ Sheet Words)": args.dataset_dir / "hard_negatives_test.jsonl",
        "test (Combined Stratified Test)": args.dataset_dir / "test.jsonl",
    }

    lines: list[str] = []
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    disk_mb = sum(f.stat().st_size for f in args.int8_dir.rglob("*") if f.is_file()) / (1024 * 1024)
    tfidf_mb = args.tfidf_pkl.stat().st_size / (1024 * 1024)

    lines.append(f"# Citation Exclusion Classifier — Evaluation Report ({now})")
    lines.append("")
    lines.append("## Model Summary")
    lines.append("")
    lines.append("- **Base model**: `intfloat/multilingual-e5-small` (**MIT License**), vocab-pruned to ~32k Latin/TR/EN tokens")
    lines.append(f"- **INT8 ONNX bundle size**: **{disk_mb:.2f} MB** (`{args.int8_dir}`)")
    lines.append(f"- **Calibrated temperature**: `T = {clf.temperature}`, default exclusion threshold = `{clf.default_threshold}`")
    lines.append(f"- **TF-IDF baseline size**: `{tfidf_mb:.2f} MB`")
    lines.append(f"- **Legacy sheet word rules**: `{len(sheet_words)}` entries from `{args.sheet_tsv}` (deterministic `@year-before` & `@non-doi-url` evaluated separately as shared rules)")
    lines.append("")

    # 1. Head-to-head table across all 4 test suites
    lines.append("## 1. Head-to-Head Comparison (Binary Exclude vs. Verify)")
    lines.append("")
    lines.append(
        "| Benchmark Split | System | Exclude Precision | Exclude Recall | Exclude F1 | Journal False-Excl Rate | 8-Class Macro-F1 |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|")

    cached_outputs: dict[str, dict] = {}
    for title, path in splits.items():
        texts, y = load_split(path)
        sheet_excl, sheet_reasons = predict_sheet_binary(texts, sheet_words)
        tfidf_probs = tfidf_pipe.predict_proba(texts)
        ml_probs = clf.predict_proba(texts)

        tfidf_cls, tfidf_excl = apply_threshold(tfidf_probs, clf.default_threshold)
        ml_cls, ml_excl = apply_threshold(ml_probs, clf.default_threshold)

        cached_outputs[title] = {
            "texts": texts,
            "y": y,
            "sheet_excl": sheet_excl,
            "sheet_reasons": sheet_reasons,
            "tfidf_probs": tfidf_probs,
            "ml_probs": ml_probs,
            "ml_cls": ml_cls,
            "ml_excl": ml_excl,
        }

        for sys_name, p_excl, p_cls in [
            ("Legacy `exclusion-list.tsv`", sheet_excl, None),
            ("TF-IDF + Linear baseline", tfidf_excl, tfidf_cls),
            ("**Pruned E5-small INT8 ONNX**", ml_excl, ml_cls),
        ]:
            m = binary_metrics(y, p_excl)
            jfe = f"{m['journal_false_excl']:.1%}" if not np.isnan(m["journal_false_excl"]) else "—"
            mf1 = (
                f"{f1_score(y, p_cls, average='macro', zero_division=0):.3f}"
                if p_cls is not None
                else "—"
            )
            lines.append(
                f"| {title} | {sys_name} | {m['precision']:.3f} | {m['recall']:.3f} | {m['f1']:.3f} | {jfe} | {mf1} |"
            )

    # 2. Confidence threshold sweep on Real PDFs (`kaynaklar_test`) + Combined `test`
    lines.append("")
    lines.append("## 2. Confidence Threshold Sweep (Safety vs. Recall Trade-off)")
    lines.append("")
    lines.append("Lower Journal False-Excl Rate = safer (fewer real journal articles accidentally skipped as Muaf).")
    lines.append("")
    lines.append("| Split | Threshold | Exclude Precision | Exclude Recall | Exclude F1 | Journal False-Excl Rate (FP/N_journal) |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for split_key in [
        "kaynaklar_test (Real PDFs, held-out)",
        "test (Combined Stratified Test)",
    ]:
        data = cached_outputs[split_key]
        for th in (0.50, 0.60, 0.70, 0.80, 0.90):
            _, p_excl = apply_threshold(data["ml_probs"], th)
            m = binary_metrics(data["y"], p_excl)
            j_tot = m["tn"] + m["fp"]
            lines.append(
                f"| {split_key.split(' ')[0]} | {th:.2f} | {m['precision']:.3f} | {m['recall']:.3f} | {m['f1']:.3f} | {m['journal_false_excl']:.2%} ({m['fp']}/{j_tot}) |"
            )

    # 3. Per-class classification report on combined test + kaynaklar_test
    lines.append("")
    lines.append("## 3. Per-Class 8-Way Classification Metrics (INT8 ONNX)")
    lines.append("")
    for split_key in [
        "test (Combined Stratified Test)",
        "kaynaklar_test (Real PDFs, held-out)",
    ]:
        data = cached_outputs[split_key]
        present = sorted(set(data["y"].tolist()) | set(data["ml_cls"].tolist()))
        rep = classification_report(
            data["y"],
            data["ml_cls"],
            labels=present,
            target_names=[ID2LABEL[i] for i in present],
            digits=3,
            zero_division=0,
        )
        lines.append(f"### {split_key}")
        lines.append("```")
        lines.append(rep.rstrip())
        lines.append("```")
        lines.append("")

    # 4. Concrete ML vs. Legacy Sheet Diffs on Held-out Real PDFs (`kaynaklar_test`)
    k_data = cached_outputs["kaynaklar_test (Real PDFs, held-out)"]
    lines.append("## 4. Qualitative Diff on Held-Out Real PDFs (`kaynaklar_test`)")
    lines.append("")

    caught_by_ml = []
    fixed_fp_by_ml = []
    ml_errors = []
    for i, text in enumerate(k_data["texts"]):
        true_lbl = ID2LABEL[int(k_data["y"][i])]
        pred_lbl = ID2LABEL[int(k_data["ml_cls"][i])]
        conf = float(k_data["ml_probs"][i, int(k_data["ml_cls"][i])])
        s_excl = int(k_data["sheet_excl"][i])
        m_excl = int(k_data["ml_excl"][i])

        if true_lbl != "journal_article" and m_excl == 1 and s_excl == 0:
            caught_by_ml.append((true_lbl, pred_lbl, conf, text))
        elif true_lbl == "journal_article" and s_excl == 1 and m_excl == 0:
            fixed_fp_by_ml.append((k_data["sheet_reasons"][i], pred_lbl, conf, text))
        elif (true_lbl == "journal_article" and m_excl == 1) or (true_lbl != "journal_article" and m_excl == 0):
            ml_errors.append((true_lbl, pred_lbl, conf, text))

    lines.append(f"### A. Exclusions Caught by ML but Missed by Legacy Sheet ({len(caught_by_ml)} total)")
    for true_lbl, pred_lbl, conf, text in caught_by_ml[:20]:
        lines.append(f"- **True `{true_lbl}` → Pred `{pred_lbl}` ({conf:.2f})**: {text[:160]}")
    lines.append("")

    lines.append(f"### B. Sheet False Positives Fixed by ML ({len(fixed_fp_by_ml)} total)")
    for s_reason, pred_lbl, conf, text in fixed_fp_by_ml[:15]:
        lines.append(f"- **Sheet `{s_reason}` → ML `{pred_lbl}` ({conf:.2f})**: {text[:160]}")
    lines.append("")

    lines.append(f"### C. Remaining ML Binary Errors on `kaynaklar_test` ({len(ml_errors)} total)")
    for true_lbl, pred_lbl, conf, text in ml_errors[:20]:
        lines.append(f"- **True `{true_lbl}` → Pred `{pred_lbl}` ({conf:.2f})**: {text[:160]}")
    lines.append("")

    # 5. Latency & Footprint
    bench = bench_latency_and_memory(clf, k_data["texts"])
    lines.append("## 5. CPU Latency, Memory & Disk Footprint")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---:|")
    lines.append(f"| INT8 ONNX bundle on disk | **{disk_mb:.2f} MB** |")
    lines.append(f"| Single-citation p50 latency (CPU, 1 thread) | **{bench['single_p50_ms']:.2f} ms** |")
    lines.append(f"| Single-citation p95 latency (CPU, 1 thread) | **{bench['single_p95_ms']:.2f} ms** |")
    lines.append(f"| Batch-50 PDF total latency (CPU, 1 thread) | **{bench['batch50_mean_ms']:.1f} ms** |")
    lines.append(f"| Process RSS after inference | {bench['rss_mb']:.1f} MB |")
    lines.append("")

    report_text = "\n".join(lines)
    args.reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = args.reports_dir / f"eval_{now}.md"
    report_path.write_text(report_text, encoding="utf-8")

    print(report_text)
    print(f"\nSaved report to {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
