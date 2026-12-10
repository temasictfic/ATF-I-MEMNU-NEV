"""Export fine-tuned exclusion classifier to FP32 ONNX + dynamic INT8 ONNX and verify parity.

Uses PyTorch's native `torch.onnx.export` + `onnxruntime.quantization.quantize_dynamic`
directly (no `optimum` / `diffusers` dependency issues).

Produces a production-ready minimal bundle under `models/exclusion-clf-int8/`:
  - model_quantized.onnx  (~33-36 MB)
  - config.json           (with id2label, exclusion_temperature, exclusion_default_threshold)
  - tokenizer.json        (~1.5 MB pruned Unigram tokenizer)

Verifies numerical parity between PyTorch FP32, ONNX FP32, and ONNX INT8 using ONLY
`onnxruntime` + `tokenizers` + `numpy` (matching the production desktop backend).

Usage:
    python -m backend.training.exclusion.export_onnx
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np

try:
    from backend.training.exclusion.schema import MAX_SEQ_LENGTH
except ModuleNotFoundError:
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from backend.training.exclusion.schema import MAX_SEQ_LENGTH

DEFAULT_CHECKPOINT = Path("backend/training/exclusion/models/finetuned")
DEFAULT_ONNX_FP32 = Path("backend/training/exclusion/models/finetuned-onnx")
DEFAULT_ONNX_INT8 = Path("backend/training/exclusion/models/exclusion-clf-int8")
DEFAULT_VAL_JSONL = Path("backend/training/exclusion/data/dataset/validation.jsonl")


def _run_ort_logits(onnx_file: Path, tokenizer_json: Path, texts: list[str], pad_id: int) -> np.ndarray:
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(tokenizer_json))
    tok.enable_truncation(max_length=MAX_SEQ_LENGTH)
    tok.enable_padding(pad_id=pad_id, pad_token="<pad>")

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess_opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_file), sess_options=sess_opts, providers=["CPUExecutionProvider"])
    input_names = {i.name for i in sess.get_inputs()}

    out_chunks = []
    for i in range(0, len(texts), 32):
        batch = texts[i : i + 32]
        encs = tok.encode_batch(batch)
        input_ids = np.array([e.ids for e in encs], dtype=np.int64)
        attention_mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
        feeds = {"input_ids": input_ids, "attention_mask": attention_mask}
        if "token_type_ids" in input_names:
            feeds["token_type_ids"] = np.zeros_like(input_ids)
        logits = sess.run(None, feeds)[0]
        out_chunks.append(logits)
    return np.concatenate(out_chunks, axis=0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    parser.add_argument("--onnx-dir", type=Path, default=DEFAULT_ONNX_FP32)
    parser.add_argument("--int8-dir", type=Path, default=DEFAULT_ONNX_INT8)
    parser.add_argument("--val-jsonl", type=Path, default=DEFAULT_VAL_JSONL)
    parser.add_argument("--opset", type=int, default=17)
    args = parser.parse_args()

    if not args.checkpoint.exists():
        print(f"error: checkpoint {args.checkpoint} does not exist", file=sys.stderr)
        return 2

    import torch
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    print(f"1. Exporting {args.checkpoint} to FP32 ONNX (opset {args.opset})...")
    if args.onnx_dir.exists():
        shutil.rmtree(args.onnx_dir)
    args.onnx_dir.mkdir(parents=True, exist_ok=True)

    pt_tok = AutoTokenizer.from_pretrained(str(args.checkpoint))
    pt_model = AutoModelForSequenceClassification.from_pretrained(str(args.checkpoint))
    pt_model.eval().cpu()

    dummy = pt_tok(
        ["Smith, J. (2022). Sample academic reference. Journal of Testing, 1(1), 1-10."],
        return_tensors="pt",
    )
    fp32_path = args.onnx_dir / "model.onnx"

    class _LogitsWrapper(torch.nn.Module):
        def __init__(self, inner):
            super().__init__()
            self.inner = inner

        def forward(self, input_ids, attention_mask, token_type_ids):
            return self.inner(
                input_ids=input_ids,
                attention_mask=attention_mask,
                token_type_ids=token_type_ids,
            ).logits

    wrapper = _LogitsWrapper(pt_model).eval()
    token_type_ids = dummy.get("token_type_ids", torch.zeros_like(dummy["input_ids"]))

    export_kwargs: dict = {
        "input_names": ["input_ids", "attention_mask", "token_type_ids"],
        "output_names": ["logits"],
        "dynamic_axes": {
            "input_ids": {0: "batch", 1: "seq"},
            "attention_mask": {0: "batch", 1: "seq"},
            "token_type_ids": {0: "batch", 1: "seq"},
            "logits": {0: "batch"},
        },
        "opset_version": args.opset,
        "do_constant_folding": True,
    }
    # Force legacy TorchScript ONNX exporter on PyTorch 2.6+ so dynamic axes and
    # onnxruntime quantization work cleanly without dynamo external-data quirks.
    try:
        torch.onnx.export(
            wrapper,
            (dummy["input_ids"], dummy["attention_mask"], token_type_ids),
            str(fp32_path),
            dynamo=False,
            **export_kwargs,
        )
    except TypeError:
        torch.onnx.export(
            wrapper,
            (dummy["input_ids"], dummy["attention_mask"], token_type_ids),
            str(fp32_path),
            **export_kwargs,
        )

    shutil.copy2(args.checkpoint / "tokenizer.json", args.onnx_dir / "tokenizer.json")
    for extra in ("config.json", "tokenizer_config.json", "special_tokens_map.json", "exclusion_meta.json"):
        src = args.checkpoint / extra
        if src.exists():
            shutil.copy2(src, args.onnx_dir / extra)

    print("2. Dynamic INT8 quantization (per-channel QInt8)...")
    if args.int8_dir.exists():
        shutil.rmtree(args.int8_dir)
    args.int8_dir.mkdir(parents=True, exist_ok=True)

    int8_path = args.int8_dir / "model_quantized.onnx"
    quantize_dynamic(
        model_input=str(fp32_path),
        model_output=str(int8_path),
        weight_type=QuantType.QInt8,
        per_channel=True,
    )

    shutil.copy2(args.checkpoint / "config.json", args.int8_dir / "config.json")
    shutil.copy2(args.checkpoint / "tokenizer.json", args.int8_dir / "tokenizer.json")
    if (args.checkpoint / "exclusion_meta.json").exists():
        shutil.copy2(args.checkpoint / "exclusion_meta.json", args.int8_dir / "exclusion_meta.json")

    # 3. Parity verification (PyTorch FP32 vs ONNX FP32 vs ONNX INT8)
    print("3. Verifying PyTorch <-> ONNX FP32 <-> ONNX INT8 parity...")
    if args.val_jsonl.exists():
        val_texts = [json.loads(l)["text"] for l in args.val_jsonl.open("r", encoding="utf-8") if l.strip()][:200]
    else:
        val_texts = [
            "Smith, J. (2022). Deep learning in medicine. Nature Medicine, 28(3), 401-412.",
            "TÜİK (2023). Türkiye Sağlık Araştırması. Ankara.",
            "Hatcher, A. (2002). Algebraic Topology. Cambridge University Press.",
        ]

    cfg = json.loads((args.int8_dir / "config.json").read_text(encoding="utf-8"))
    pad_id = int(cfg.get("pad_token_id", 1))

    pt_chunks = []
    with torch.no_grad():
        for i in range(0, len(val_texts), 32):
            enc = pt_tok(val_texts[i : i + 32], padding=True, truncation=True, max_length=MAX_SEQ_LENGTH, return_tensors="pt")
            pt_chunks.append(pt_model(**enc).logits.numpy())
    pt_logits = np.concatenate(pt_chunks, axis=0)

    fp32_logits = _run_ort_logits(fp32_path, args.onnx_dir / "tokenizer.json", val_texts, pad_id)
    int8_logits = _run_ort_logits(int8_path, args.int8_dir / "tokenizer.json", val_texts, pad_id)

    fp32_diff = float(np.max(np.abs(pt_logits - fp32_logits)))
    int8_agree = float(np.mean(np.argmax(pt_logits, axis=-1) == np.argmax(int8_logits, axis=-1)))

    def dir_size_mb(p: Path) -> float:
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) / (1024 * 1024)

    print()
    print(f"FP32 max |PT - ONNX| : {fp32_diff:.6f}")
    print(f"INT8 top-1 agreement : {int8_agree:.2%} (n={len(val_texts)})")
    print(f"Checkpoint (HF)      : {dir_size_mb(args.checkpoint):.2f} MB")
    print(f"ONNX FP32            : {dir_size_mb(args.onnx_dir):.2f} MB")
    print(f"ONNX INT8 bundle     : {dir_size_mb(args.int8_dir):.2f} MB")
    for f in sorted(args.int8_dir.iterdir()):
        print(f"  - {f.name:24s} {f.stat().st_size / (1024 * 1024):.2f} MB")

    assert fp32_diff < 1e-3, f"ONNX FP32 parity failed: max diff {fp32_diff}"
    assert int8_agree >= 0.97, f"INT8 top-1 agreement too low: {int8_agree:.2%}"
    return 0


if __name__ == "__main__":
    sys.exit(main())
