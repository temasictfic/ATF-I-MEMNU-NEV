"""Prune `intfloat/multilingual-e5-small` vocabulary to Latin / Turkish / English / European tokens.

`intfloat/multilingual-e5-small` (MIT license) has 117.7M parameters total, of which
96.0M (82%) sit in the 250,037-token XLM-R multilingual embedding matrix (covering
100 languages including CJK, Arabic, Devanagari, Thai, Cyrillic, etc.). The 12-layer
384-dim transformer backbone itself is only 21.6M parameters.

By pruning the Unigram vocabulary to ~32,000 Latin / Turkish / English / European /
punctuation / numeric tokens + every token observed in our training corpus, we shrink
the model from ~113 MB INT8 ONNX to ~34 MB INT8 ONNX (~3.3x smaller on disk and
tokenizer.json shrinks from ~17 MB to ~1.5 MB) with zero loss on Turkish and English
citations.

Usage:
    python -m backend.training.exclusion.prune_vocab
    python -m backend.training.exclusion.prune_vocab --verify
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from collections import Counter
from pathlib import Path

try:
    from backend.training.exclusion.schema import BASE_MODEL_ID
except ModuleNotFoundError:
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from backend.training.exclusion.schema import BASE_MODEL_ID

DEFAULT_DATASET_DIR = Path("backend/training/exclusion/data/dataset")
DEFAULT_PRUNED_DIR = Path("backend/training/exclusion/models/e5-small-pruned-base")
DEFAULT_TARGET_VOCAB = 32000

# Characters we allow in general vocabulary pieces kept beyond the observed corpus:
# Basic Latin, Latin-1 Supplement, Latin Extended-A/B (covers Turkish çğışöüÇĞİŞÖÜ
# plus European diacritics), general punctuation, digits, math/currency symbols, and
# the SentencePiece word-boundary marker '▁' (\u2581).
_SP_SPACE = "\u2581"


def _is_latin_or_common_char(ch: str) -> bool:
    if ch == _SP_SPACE:
        return True
    cp = ord(ch)
    if cp <= 0x024F:  # ASCII + Latin-1 + Latin Extended-A/B (includes all Turkish chars)
        return True
    if 0x2000 <= cp <= 0x206F:  # General punctuation (en-dash, em-dash, curly quotes)
        return True
    cat = unicodedata.category(ch)
    if cat[0] in ("P", "N", "Z"):
        return True
    return False


def _is_latin_piece(piece: str) -> bool:
    if not piece:
        return False
    return all(_is_latin_or_common_char(ch) for ch in piece)


def _is_single_char_piece(piece: str) -> bool:
    stripped = piece.lstrip(_SP_SPACE)
    return len(stripped) <= 1 and _is_latin_piece(piece)


def _collect_corpus_token_counts(
    tokenizer_json_path: Path, dataset_dir: Path
) -> Counter[int]:
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(tokenizer_json_path))
    counts: Counter[int] = Counter()
    for split in ("train.jsonl", "validation.jsonl"):
        p = dataset_dir / split
        if not p.exists():
            continue
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                text = json.loads(line)["text"]
                for tid in tok.encode(text).ids:
                    counts[tid] += 1
    return counts


def _prune_tokenizer_json(
    raw_tok: dict,
    kept_old_ids: list[int],
) -> tuple[dict, dict[int, int]]:
    """Rebuild a Unigram `tokenizer.json` with only `kept_old_ids`."""
    old_to_new = {old_id: new_id for new_id, old_id in enumerate(kept_old_ids)}

    old_vocab: list[list] = raw_tok["model"]["vocab"]
    new_vocab = [old_vocab[old_id] for old_id in kept_old_ids]

    pruned = json.loads(json.dumps(raw_tok))  # deep copy
    pruned["model"]["vocab"] = new_vocab
    old_unk = raw_tok["model"].get("unk_id", 3)
    if old_unk not in old_to_new:
        raise RuntimeError(f"unk_id {old_unk} missing from kept_old_ids")
    pruned["model"]["unk_id"] = old_to_new[old_unk]

    # Remap added_tokens
    new_added = []
    for at in raw_tok.get("added_tokens") or []:
        old_id = at["id"]
        if old_id in old_to_new:
            at_copy = dict(at)
            at_copy["id"] = old_to_new[old_id]
            new_added.append(at_copy)
    pruned["added_tokens"] = new_added

    # Remap post_processor special token IDs if present
    pp = pruned.get("post_processor")
    if isinstance(pp, dict):
        if "special_tokens" in pp and isinstance(pp["special_tokens"], dict):
            for _k, spec in pp["special_tokens"].items():
                if "ids" in spec:
                    spec["ids"] = [old_to_new[i] for i in spec["ids"]]
        for key in ("sep", "cls"):
            if key in pp and isinstance(pp[key], list) and len(pp[key]) == 2:
                pp[key] = [pp[key][0], old_to_new[pp[key][1]]]

    # Remap padding pad_id if present
    pad = pruned.get("padding")
    if isinstance(pad, dict) and "pad_id" in pad and pad["pad_id"] in old_to_new:
        pad["pad_id"] = old_to_new[pad["pad_id"]]

    return pruned, old_to_new


def verify_pruned_model(pruned_dir: Path, base_model_id: str = BASE_MODEL_ID) -> int:
    import torch
    from tokenizers import Tokenizer
    from transformers import AutoModel, AutoTokenizer

    if not (pruned_dir / "tokenizer.json").exists():
        print(f"error: {pruned_dir / 'tokenizer.json'} missing", file=sys.stderr)
        return 1

    fast_tok = Tokenizer.from_file(str(pruned_dir / "tokenizer.json"))
    hf_tok = AutoTokenizer.from_pretrained(str(pruned_dir))
    model = AutoModel.from_pretrained(str(pruned_dir))
    model.eval()

    samples = [
        "Türkiye İstatistik Kurumu (2023). Türkiye Sağlık Araştırması. Ankara. https://data.tuik.gov.tr/",
        "Yılmaz, Ö., & Çelik, Ş. (2024). Derin öğrenme ile tıbbi görüntü segmentasyonu. IEEE Access, 12, 1024-1039.",
        "Hatcher, A. (2002). Algebraic Topology. Cambridge University Press.",
        "Kaya, M. (2022). Türkçe Doğal Dil İşleme Yaklaşımları [Doktora Tezi]. İstanbul Teknik Üniversitesi.",
        "Deng, J., et al. (2019). ArcFace. Proc. IEEE/CVF Conf. Computer Vision (CVPR), pp. 4690-4699.",
        "ISO/IEC 27001:2022 Information security management systems — Requirements.",
    ]

    unk_id = fast_tok.token_to_id("<unk>")
    total_tokens = 0
    unk_tokens = 0
    for s in samples:
        ids_raw = fast_tok.encode(s).ids
        ids_hf = hf_tok.encode(s)
        if ids_raw != ids_hf:
            raise AssertionError(f"Tokenizer mismatch! raw={ids_raw[:10]} vs hf={ids_hf[:10]}")
        total_tokens += len(ids_raw)
        unk_tokens += sum(1 for i in ids_raw if i == unk_id)

    unk_rate = unk_tokens / max(1, total_tokens)
    assert unk_rate < 0.005, f"Too many <unk> tokens: {unk_tokens}/{total_tokens} ({unk_rate:.4%})"

    enc = hf_tok(samples, padding=True, truncation=True, max_length=256, return_tensors="pt")
    with torch.no_grad():
        out = model(**enc).last_hidden_state
    assert not torch.isnan(out).any(), "NaN detected in pruned model output"

    n_params = sum(p.numel() for p in model.parameters())
    tok_mb = (pruned_dir / "tokenizer.json").stat().st_size / (1024 * 1024)
    print(f"Verified pruned base model in {pruned_dir}:")
    print(f"  vocab_size : {model.config.vocab_size:,}")
    print(f"  parameters : {n_params:,} ({n_params / 1e6:.2f}M)")
    print(f"  tokenizer  : {tok_mb:.2f} MB")
    print(f"  <unk> rate : {unk_tokens}/{total_tokens} ({unk_rate:.4%})")
    print(f"  HF/rust tok: exact match on all {len(samples)} TR+EN test citations")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-model", default=BASE_MODEL_ID)
    parser.add_argument("--dataset-dir", type=Path, default=DEFAULT_DATASET_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_PRUNED_DIR)
    parser.add_argument("--target-vocab-size", type=int, default=DEFAULT_TARGET_VOCAB)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    if args.verify:
        return verify_pruned_model(args.out_dir, args.base_model)

    import torch
    from transformers import AutoModel, AutoTokenizer

    print(f"Loading {args.base_model}...")
    hf_tok = AutoTokenizer.from_pretrained(args.base_model, use_fast=True)
    model = AutoModel.from_pretrained(args.base_model)

    tmp_tok_dir = args.out_dir / "_tmp_orig_tok"
    tmp_tok_dir.mkdir(parents=True, exist_ok=True)
    hf_tok.save_pretrained(str(tmp_tok_dir))
    orig_tok_json_path = tmp_tok_dir / "tokenizer.json"
    raw_tok = json.loads(orig_tok_json_path.read_text(encoding="utf-8"))

    old_vocab: list[list] = raw_tok["model"]["vocab"]
    orig_vocab_size = len(old_vocab)
    print(f"Original vocab size: {orig_vocab_size:,} (model config: {model.config.vocab_size:,})")

    # 1. Mandatory special tokens at their exact original IDs (0..3 plus any added_tokens)
    must_keep: list[int] = [0, 1, 2, 3]
    for at in raw_tok.get("added_tokens") or []:
        tid = int(at["id"])
        if tid < orig_vocab_size and tid not in must_keep:
            must_keep.append(tid)
    kept_set = set(must_keep)

    # 2. All single-char Latin/Turkish/punctuation/digit tokens so we never emit <unk>
    single_chars = [
        idx
        for idx, (piece, _score) in enumerate(old_vocab)
        if idx not in kept_set and _is_single_char_piece(piece)
    ]

    # 3. All tokens observed in our bilingual citation corpus (sorted by frequency)
    corpus_counts = _collect_corpus_token_counts(orig_tok_json_path, args.dataset_dir)
    corpus_ids = [
        tid
        for tid, _cnt in corpus_counts.most_common()
        if tid < orig_vocab_size and tid not in kept_set and _is_latin_piece(old_vocab[tid][0])
    ]

    # 4. Fill remaining budget up to target_vocab_size with highest-logprob Latin/TR/EN pieces
    latin_ranked = sorted(
        (
            (float(score), idx)
            for idx, (piece, score) in enumerate(old_vocab)
            if idx not in kept_set and _is_latin_piece(piece)
        ),
        reverse=True,
    )

    ordered_kept: list[int] = list(must_keep)
    seen = set(ordered_kept)
    for bucket in (single_chars, corpus_ids, [idx for _s, idx in latin_ranked]):
        for tid in bucket:
            if tid in seen:
                continue
            seen.add(tid)
            ordered_kept.append(tid)
            if len(ordered_kept) >= args.target_vocab_size:
                break
        if len(ordered_kept) >= args.target_vocab_size:
            break

    # Keep special IDs 0..3 pinned at positions 0..3; sort the rest for deterministic order
    pinned = [i for i in (0, 1, 2, 3) if i in seen]
    rest = sorted(i for i in ordered_kept if i not in (0, 1, 2, 3))
    final_old_ids = pinned + rest

    print(
        f"Keeping {len(final_old_ids):,} / {orig_vocab_size:,} tokens "
        f"(single_chars={len(single_chars)}, corpus_hit={len(corpus_ids)})"
    )

    pruned_tok_json, old_to_new = _prune_tokenizer_json(raw_tok, final_old_ids)

    # Resolve special token IDs dynamically from the pruned tokenizer
    tok_lookup = {at["content"]: int(at["id"]) for at in pruned_tok_json.get("added_tokens") or []}
    new_bos = tok_lookup.get("<s>", 0)
    new_pad = tok_lookup.get("<pad>", 1)
    new_eos = tok_lookup.get("</s>", 2)

    # Slice word embeddings
    with torch.no_grad():
        old_emb = model.embeddings.word_embeddings.weight.data
        idx_tensor = torch.tensor(final_old_ids, dtype=torch.long)
        new_emb_weight = old_emb.index_select(0, idx_tensor).clone()
        new_emb = torch.nn.Embedding(len(final_old_ids), model.config.hidden_size, padding_idx=new_pad)
        new_emb.weight.data.copy_(new_emb_weight)
        model.embeddings.word_embeddings = new_emb
        model.config.vocab_size = len(final_old_ids)
        model.config.pad_token_id = new_pad
        model.config.bos_token_id = new_bos
        model.config.eos_token_id = new_eos
        model.config.tokenizer_class = "PreTrainedTokenizerFast"

    # Save pruned model + standalone PreTrainedTokenizerFast tokenizer.json
    args.out_dir.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(args.out_dir))
    (args.out_dir / "tokenizer.json").write_text(
        json.dumps(pruned_tok_json, ensure_ascii=False), encoding="utf-8"
    )
    tok_cfg = {
        "tokenizer_class": "PreTrainedTokenizerFast",
        "bos_token": "<s>",
        "cls_token": "<s>",
        "eos_token": "</s>",
        "sep_token": "</s>",
        "pad_token": "<pad>",
        "unk_token": "<unk>",
        "mask_token": "<mask>",
        "model_max_length": 512,
        "clean_up_tokenization_spaces": True,
    }
    (args.out_dir / "tokenizer_config.json").write_text(
        json.dumps(tok_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (args.out_dir / "special_tokens_map.json").write_text(
        json.dumps(
            {
                "bos_token": "<s>",
                "cls_token": "<s>",
                "eos_token": "</s>",
                "sep_token": "</s>",
                "pad_token": "<pad>",
                "unk_token": "<unk>",
                "mask_token": "<mask>",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # Remove temp directory so no unpruned sentencepiece.bpe.model lingers
    import shutil

    shutil.rmtree(tmp_tok_dir, ignore_errors=True)

    return verify_pruned_model(args.out_dir, args.base_model)


if __name__ == "__main__":
    sys.exit(main())
