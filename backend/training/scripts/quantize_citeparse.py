"""Reproducibly quantize `hedwigai/citeparse-32m` ONNX to QUInt8 dynamic INT8.

ModernBERT exhibits x86 U8S8 saturation with signed `QuantType.QInt8` (~76.5%
token agreement), whereas `quant_pre_process` + `QuantType.QUInt8` with
`per_channel=True` achieves ~98.9% token agreement at 31.0 MB.

Usage:
    uv run --with onnx --with onnxruntime --with huggingface_hub python backend/training/scripts/quantize_citeparse.py
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

MODEL_ID = "hedwigai/citeparse-32m"
DEFAULT_OUT_DIR = Path("backend/models/citation-ner-int8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--model-id", default=MODEL_ID)
    args = parser.parse_args()

    from huggingface_hub import hf_hub_download
    from onnxruntime.quantization import QuantType, quant_pre_process, quantize_dynamic

    args.out_dir.mkdir(parents=True, exist_ok=True)
    fp32_onnx = Path(hf_hub_download(args.model_id, "onnx/model.onnx"))
    pre_onnx = args.out_dir / "_pre.onnx"
    int8_onnx = args.out_dir / "model_quantized.onnx"

    print(f"Pre-processing {fp32_onnx}...")
    quant_pre_process(str(fp32_onnx), str(pre_onnx), skip_symbolic_shape=True)
    print(f"Quantizing to QUInt8 per-channel -> {int8_onnx}...")
    quantize_dynamic(
        model_input=str(pre_onnx),
        model_output=str(int8_onnx),
        weight_type=QuantType.QUInt8,
        per_channel=True,
    )
    pre_onnx.unlink(missing_ok=True)

    for fname in ("config.json", "tokenizer.json", "tokenizer_config.json"):
        src = Path(hf_hub_download(args.model_id, fname))
        shutil.copy2(src, args.out_dir / fname)

    print("\nManifest entries:")
    for fname in ("model_quantized.onnx", "config.json", "tokenizer.json"):
        p = args.out_dir / fname
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        print(f"  {fname:24s} size={p.stat().st_size:10d} sha256={sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
