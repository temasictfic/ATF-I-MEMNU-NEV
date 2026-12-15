# Citation Exclusion Classifier — Training Pipeline

Distills [`jhu-clsp/mmBERT-base`](https://huggingface.co/jhu-clsp/mmBERT-base) (**MIT License**) into a vocabulary-pruned (68.5k BPE tokens) [`hotchpotch/bekko-embedding-v1-a25m`](https://huggingface.co/hotchpotch/bekko-embedding-v1-a25m) (13-layer ModernBERT, 24.9M active params, **MIT License**) for 8-class scholarly reference-type classification with [`citeparse-32m-int8`](https://huggingface.co/temasictfic/citeparse-32m-int8) structural prefix cues, then exports a compact **~49.4 MB `QUInt8` per-channel INT8 ONNX** model (`temasictfic/bekko-a25m-exclusion-int8`) for fast CPU inference (`onnxruntime` + `tokenizers` + `numpy`, zero PyTorch/Transformers at runtime).

## 8-Class Taxonomy

| ID | Label | Turkish | English | Default Muaf? |
|---|---|---|---|---|
| 0 | `journal_article` | Dergi Makalesi | Journal Article | No (Verify) |
| 1 | `proceedings_article` | Bildiri | Conference Proceeding | Yes |
| 2 | `book` | Kitap / Kitap Bölümü | Book / Chapter | Yes |
| 3 | `dataset` | Veri Seti | Dataset | Yes |
| 4 | `thesis` | Tez | Thesis / Dissertation | Yes |
| 5 | `patent` | Patent | Patent | Yes |
| 6 | `preprint` | Ön Baskı | Preprint | Yes |
| 7 | `report_other` | Kurum / Rapor / Diğer | Report / Standard / Other | Yes |

## Recommended Workflow — Google Colab T4 (Zero Heavy Local Deps)

No local PyTorch / Transformers / Optimum installation needed:

```bash
# 1. Verify / regenerate the 500 real PDF reference labels
uv run python -m backend.training.exclusion.label_kaynaklar

# 2. (Optional) Collect Crossref + OpenAlex CC0 corpus locally (~2 MB JSONL);
#    if skipped, Colab collects it automatically in Cell 3.
uv run --with requests python -m backend.training.exclusion.collect_corpus

# 3. Pack the tiny Colab bundle (~1–2 MB zip, stdlib only)
uv run python -m backend.training.exclusion.pack_colab
# -> backend/training/exclusion/data/exclusion_colab_bundle.zip
```

Then in **Google Colab**:
1. Open `backend/training/notebooks/train_exclusion_classifier.ipynb`.
2. Set **Runtime → Change runtime type → T4 GPU**.
3. Run all cells (upload `exclusion_colab_bundle.zip` when Cell 2 prompts).
4. Colab runs vocab pruning → fine-tuning + temperature calibration + TF-IDF baseline → FP32/INT8 ONNX export + parity check → head-to-head benchmark vs `exclusion-list.tsv` (~4–5 minutes total).
5. Download `exclusion_colab_outputs.zip` (~35 MB) and extract:
   - `exclusion-clf-int8/*` → `backend/training/exclusion/models/exclusion-clf-int8/` (and `backend/models/citation-exclusion-int8/` in Phase 2)
   - `reports/eval_*.md` → `backend/training/exclusion/reports/`

## Optional Local GPU Runbook

If you have a local CUDA environment (`backend/training/.venv`):

```bash
python -m backend.training.exclusion.label_kaynaklar
python -m backend.training.exclusion.collect_corpus
python -m backend.training.exclusion.prune_vocab
python -m backend.training.exclusion.train
python -m backend.training.exclusion.export_onnx
python -m backend.training.exclusion.evaluate_vs_sheet
```

## Outputs

- **Committed ground truth**: `data/kaynaklar_types.jsonl`
- **Committed benchmark reports**: `reports/eval_<timestamp>.md`
- **Production ONNX bundle** (gitignored, distributed via manifest in Phase 2): `models/exclusion-clf-int8/` (`model_quantized.onnx`, `config.json`, `tokenizer.json`)
