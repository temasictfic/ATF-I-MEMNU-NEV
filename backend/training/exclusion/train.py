"""Fine-tune vocab-pruned `intfloat/multilingual-e5-small` for 8-class citation type classification.

Also trains a fast Char+Word TF-IDF + LogisticRegression baseline on the exact same
splits so `evaluate_vs_sheet.py` can compare:
  1. Legacy `exclusion-list.tsv` rules
  2. Lightweight TF-IDF + Linear baseline (~3 MB)
  3. Fine-tuned pruned `multilingual-e5-small` INT8 ONNX (~35 MB)

Includes post-training temperature scaling on the validation split so output
probabilities are well-calibrated for thresholded auto-exclusion.

Usage:
    python -m backend.training.exclusion.train
    python -m backend.training.exclusion.train --epochs 6 --batch-size 32
"""

from __future__ import annotations

import argparse
import json
import pickle
import sys
from collections import Counter
from pathlib import Path

import numpy as np

try:
    from backend.training.exclusion.schema import (
        DEFAULT_CONFIDENCE_THRESHOLD,
        ID2LABEL,
        LABEL2ID,
        LABELS,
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
        LABELS,
        MAX_SEQ_LENGTH,
    )

DEFAULT_BASE_MODEL = Path("backend/training/exclusion/models/e5-small-pruned-base")
DEFAULT_DATASET_DIR = Path("backend/training/exclusion/data/dataset")
DEFAULT_OUT_DIR = Path("backend/training/exclusion/models/finetuned")
DEFAULT_TFIDF_OUT = Path("backend/training/exclusion/models/tfidf-baseline.pkl")
SEED = 20261210


def _load_jsonl(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def train_tfidf_baseline(train_recs: list[dict], out_path: Path) -> None:
    """Train a strong Char(3-5) + Word(1-2) TF-IDF + LogisticRegression baseline."""
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import FeatureUnion, Pipeline

    texts = [r["text"] for r in train_recs]
    y = [LABEL2ID[r["label"]] for r in train_recs]

    pipe = Pipeline(
        [
            (
                "feats",
                FeatureUnion(
                    [
                        ("word", TfidfVectorizer(ngram_range=(1, 2), min_df=2, max_features=35000, sublinear_tf=True)),
                        ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=3, max_features=45000, sublinear_tf=True)),
                    ]
                ),
            ),
            (
                "clf",
                LogisticRegression(
                    C=4.0,
                    max_iter=1000,
                    class_weight="balanced",
                    random_state=SEED,
                ),
            ),
        ]
    )
    pipe.fit(texts, y)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as f:
        pickle.dump(pipe, f)
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"Saved TF-IDF baseline to {out_path} ({size_mb:.2f} MB)")


def _fit_temperature(logits: np.ndarray, labels: np.ndarray) -> float:
    """Find scalar temperature T in [0.3, 5.0] minimizing validation cross-entropy."""
    best_t = 1.0
    best_nll = float("inf")
    for t in np.linspace(0.3, 4.0, 149):
        scaled = logits / t
        scaled = scaled - np.max(scaled, axis=-1, keepdims=True)
        log_probs = scaled - np.log(np.sum(np.exp(scaled), axis=-1, keepdims=True))
        nll = float(-np.mean(log_probs[np.arange(len(labels)), labels]))
        if nll < best_nll:
            best_nll = nll
            best_t = float(t)
    return round(best_t, 4)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-model", type=Path, default=DEFAULT_BASE_MODEL)
    parser.add_argument("--dataset-dir", type=Path, default=DEFAULT_DATASET_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--tfidf-out", type=Path, default=DEFAULT_TFIDF_OUT)
    parser.add_argument("--epochs", type=int, default=6)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--lr", type=float, default=3e-5)
    parser.add_argument("--max-length", type=int, default=MAX_SEQ_LENGTH)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--skip-tfidf", action="store_true")
    args = parser.parse_args()

    if not args.base_model.exists():
        print(f"error: base model {args.base_model} not found; run prune_vocab.py first", file=sys.stderr)
        return 2

    train_recs = _load_jsonl(args.dataset_dir / "train.jsonl")
    val_recs = _load_jsonl(args.dataset_dir / "validation.jsonl")
    print(f"Loaded train={len(train_recs)}, validation={len(val_recs)}")

    if not args.skip_tfidf:
        print("Training TF-IDF + LogisticRegression baseline...")
        train_tfidf_baseline(train_recs, args.tfidf_out)

    import torch
    from datasets import Dataset
    from sklearn.metrics import accuracy_score, f1_score
    from transformers import (
        AutoModelForSequenceClassification,
        AutoTokenizer,
        DataCollatorWithPadding,
        EarlyStoppingCallback,
        Trainer,
        TrainingArguments,
    )

    device_desc = f"CUDA ({torch.cuda.get_device_name(0)})" if torch.cuda.is_available() else "CPU"
    print(f"Fine-tuning {args.base_model} on {device_desc}...")

    tokenizer = AutoTokenizer.from_pretrained(str(args.base_model))
    model = AutoModelForSequenceClassification.from_pretrained(
        str(args.base_model),
        num_labels=len(LABELS),
        id2label={i: lbl for i, lbl in ID2LABEL.items()},
        label2id=LABEL2ID,
    )

    # Mild sqrt inverse-frequency class weights + gentle 1.15x weight on journal_article
    # to discourage false-excluding real peer-reviewed journal articles.
    counts = Counter(LABEL2ID[r["label"]] for r in train_recs)
    total = sum(counts.values())
    raw_weights = np.array(
        [np.sqrt(total / max(1, counts[i])) for i in range(len(LABELS))],
        dtype=np.float32,
    )
    raw_weights[LABEL2ID["journal_article"]] *= 1.15
    class_weights = raw_weights / np.mean(raw_weights)
    print("Class weights:", {LABELS[i]: round(float(w), 3) for i, w in enumerate(class_weights)})

    train_ds = Dataset.from_dict(
        {"text": [r["text"] for r in train_recs], "label": [LABEL2ID[r["label"]] for r in train_recs]}
    )
    val_ds = Dataset.from_dict(
        {"text": [r["text"] for r in val_recs], "label": [LABEL2ID[r["label"]] for r in val_recs]}
    )

    def tokenize_fn(batch):
        return tokenizer(batch["text"], truncation=True, max_length=args.max_length)

    train_ds = train_ds.map(tokenize_fn, batched=True, remove_columns=["text"])
    val_ds = val_ds.map(tokenize_fn, batched=True, remove_columns=["text"])

    class WeightedTrainer(Trainer):
        def __init__(self, *t_args, weights: np.ndarray, **t_kwargs):
            super().__init__(*t_args, **t_kwargs)
            self._class_weights = torch.tensor(weights, dtype=torch.float32)

        def compute_loss(self, model, inputs, return_outputs=False, **kwargs):
            labels = inputs.pop("labels")
            outputs = model(**inputs)
            logits = outputs.logits
            loss_fn = torch.nn.CrossEntropyLoss(weight=self._class_weights.to(logits.device))
            loss = loss_fn(logits, labels)
            return (loss, outputs) if return_outputs else loss

    def compute_metrics(eval_pred):
        logits, labels = eval_pred
        preds = np.argmax(logits, axis=-1)
        macro_f1 = f1_score(labels, preds, average="macro", zero_division=0)
        acc = accuracy_score(labels, preds)
        # Journal-article false-exclusion rate (predicted != 0 when true == 0)
        j_mask = labels == 0
        j_false_excl = float(np.mean(preds[j_mask] != 0)) if np.any(j_mask) else 0.0
        return {
            "macro_f1": float(macro_f1),
            "accuracy": float(acc),
            "journal_false_excl": j_false_excl,
        }

    use_fp16 = torch.cuda.is_available()
    work_dir = args.out_dir / "_checkpoints"
    train_args = TrainingArguments(
        output_dir=str(work_dir),
        learning_rate=args.lr,
        per_device_train_batch_size=args.batch_size,
        per_device_eval_batch_size=args.batch_size * 2,
        num_train_epochs=args.epochs,
        weight_decay=0.01,
        warmup_ratio=0.1,
        eval_strategy="epoch",
        save_strategy="epoch",
        load_best_model_at_end=True,
        metric_for_best_model="macro_f1",
        greater_is_better=True,
        save_total_limit=2,
        fp16=use_fp16,
        logging_steps=50,
        seed=args.seed,
        report_to="none",
        dataloader_num_workers=0,
    )

    trainer = WeightedTrainer(
        model=model,
        args=train_args,
        train_dataset=train_ds,
        eval_dataset=val_ds,
        processing_class=tokenizer,
        data_collator=DataCollatorWithPadding(tokenizer=tokenizer),
        compute_metrics=compute_metrics,
        callbacks=[EarlyStoppingCallback(early_stopping_patience=2)],
        weights=class_weights,
    )

    trainer.train()

    # Post-training temperature calibration on validation split
    print("Calibrating softmax temperature on validation split...")
    val_out = trainer.predict(val_ds)
    temperature = _fit_temperature(val_out.predictions, val_out.label_ids)
    print(f"  optimal temperature T = {temperature}")
    print(f"  validation metrics    = {val_out.metrics}")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    model.config.exclusion_temperature = temperature
    model.config.exclusion_default_threshold = DEFAULT_CONFIDENCE_THRESHOLD
    trainer.save_model(str(args.out_dir))
    tokenizer.save_pretrained(str(args.out_dir))

    meta = {
        "base_model": "intfloat/multilingual-e5-small",
        "license": "MIT",
        "labels": list(LABELS),
        "temperature": temperature,
        "default_threshold": DEFAULT_CONFIDENCE_THRESHOLD,
        "val_metrics": val_out.metrics,
    }
    (args.out_dir / "exclusion_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    import shutil

    shutil.rmtree(work_dir, ignore_errors=True)
    print(f"Saved calibrated fine-tuned checkpoint to {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
