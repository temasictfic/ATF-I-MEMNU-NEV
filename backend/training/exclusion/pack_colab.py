"""Package a tiny zip (`exclusion_colab_bundle.zip`, ~2 MB) for one-upload Colab T4 training.

Bundles:
  - `backend/training/exclusion/*.py` (schema, prune_vocab, train, export_onnx, evaluate_vs_sheet, collect_corpus)
  - `backend/utils/text_cleaning.py` (exact runtime text normalizer)
  - `exclusion-list.tsv` (for head-to-head Sheet vs. ML comparison)
  - `backend/training/exclusion/data/kaynaklar_types.jsonl`
  - `backend/training/exclusion/data/dataset/*.jsonl` (if already collected locally)

Uses Python stdlib only — zero heavy local dependencies required.

Usage:
    uv run python -m backend.training.exclusion.pack_colab
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT = ROOT / "backend" / "training" / "exclusion" / "data" / "exclusion_colab_bundle.zip"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--skip-dataset",
        action="store_true",
        help="Omit pre-collected dataset/*.jsonl (Colab will run collect_corpus.py instead).",
    )
    args = parser.parse_args()

    files_to_pack: list[Path] = [
        ROOT / "exclusion-list.tsv",
        ROOT / "backend" / "__init__.py",
        ROOT / "backend" / "utils" / "__init__.py",
        ROOT / "backend" / "utils" / "text_cleaning.py",
        ROOT / "backend" / "training" / "__init__.py",
        ROOT / "backend" / "training" / "exclusion" / "__init__.py",
        ROOT / "backend" / "training" / "exclusion" / "schema.py",
        ROOT / "backend" / "training" / "exclusion" / "label_kaynaklar.py",
        ROOT / "backend" / "training" / "exclusion" / "collect_corpus.py",
        ROOT / "backend" / "training" / "exclusion" / "prune_vocab.py",
        ROOT / "backend" / "training" / "exclusion" / "train.py",
        ROOT / "backend" / "training" / "exclusion" / "export_onnx.py",
        ROOT / "backend" / "training" / "exclusion" / "evaluate_vs_sheet.py",
        ROOT / "backend" / "training" / "exclusion" / "data" / "kaynaklar_types.jsonl",
    ]

    dataset_dir = ROOT / "backend" / "training" / "exclusion" / "data" / "dataset"
    if not args.skip_dataset and dataset_dir.exists():
        files_to_pack.extend(sorted(dataset_dir.glob("*.jsonl")))
        stats = dataset_dir / "corpus_stats.json"
        if stats.exists():
            files_to_pack.append(stats)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    added = 0
    with zipfile.ZipFile(args.out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in files_to_pack:
            if not p.exists():
                continue
            arc = p.relative_to(ROOT).as_posix()
            zf.write(p, arcname=arc)
            added += 1

    size_kb = args.out.stat().st_size / 1024
    print(f"Packed {added} files into {args.out} ({size_kb:.1f} KB / {size_kb / 1024:.2f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
