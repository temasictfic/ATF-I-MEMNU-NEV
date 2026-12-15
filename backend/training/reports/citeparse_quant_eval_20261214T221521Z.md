# 3-Way NER Benchmark: Current NER INT8 vs `citeparse-32m` FP32 vs `citeparse-32m` INT8 (`20261214T221521Z`)

Quantization method validated on Google Colab: `quant_pre_process` + `quantize_dynamic(weight_type=QuantType.QUInt8, per_channel=True)`.

## 1. Disk Footprint & CPU Latency (1 thread, measured on 611 real app citations)

| Model | Bundle Size | ONNX File | p50 Latency | p95 Latency | Mean Latency |
|---|---:|---:|---:|---:|---:|
| Current NER (`citation-ner-int8`, RoBERTa INT8) | 124.15 MB | 119.50 MB | 42.7 ms | 72.5 ms | 44.3 ms |
| `citeparse-32m` FP32 ONNX | 125.89 MB | 122.47 MB | 20.3 ms | 35.2 ms | 21.1 ms |
| **`citeparse-32m` INT8 ONNX (QUInt8)** | **34.42 MB** | **31.00 MB** | **16.5 ms** | **27.5 ms** | **16.8 ms** |

**FP32 ↔ INT8 Direct Token Agreement** (500 `kaynaklar` refs, 32,697 tokens): **98.91%** token-level, **69.6%** exact full-reference match.

## 2. Real App Verification Cache (`611` High-Confidence Verified Citations, Unseen by All Models)

| Field | n | Current NER (Match / Strict) | `citeparse-32m` FP32 (Match / Strict) | `citeparse-32m` INT8 (Match / Strict) |
|---|---:|---:|---:|---:|
| `title` | 611 | 90.5% / 81.8% | 90.3% / 82.8% | 90.5% / 82.7% |
| `authors` | 602 | 92.9% / 89.2% | 94.0% / 93.0% | 94.0% / 93.0% |
| `year` | 611 | 87.4% / 87.4% | 87.6% / 87.6% | 87.6% / 87.6% |
| `journal` | 511 | 88.1% / 84.7% | 89.2% / 86.3% | 88.6% / 85.9% |
| `doi` | 311 | 91.3% / 91.3% | 92.9% / 92.9% | 92.9% / 92.9% |
| **Core-3 All Right (T+A+Y)** | 602 | **76.1%** (458/602) | **77.9%** (469/602) | **77.9%** (469/602) |

## 3. Held-Out `kaynaklar_test` (27 Real PDF Citations, Zero PDF Overlap)

| Field | n | Current NER (Exact / Fuzzy85) | `citeparse-32m` FP32 (Exact / Fuzzy85) | `citeparse-32m` INT8 (Exact / Fuzzy85) |
|---|---:|---:|---:|---:|
| `title` | 27 | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| `authors` | 27 | 96.3% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| `year` | 26 | 96.2% / 96.2% | 100.0% / 100.0% | 100.0% / 100.0% |
| `journal` | 25 | 88.0% / 88.0% | 88.0% / 88.0% | 88.0% / 88.0% |
| `volume` | 7 | 85.7% / 85.7% | 100.0% / 100.0% | 100.0% / 100.0% |
| `issue` | 6 | 16.7% / 16.7% | 100.0% / 100.0% | 100.0% / 100.0% |
| `pages` | 22 | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| `publisher` | 7 | 85.7% / 85.7% | 100.0% / 100.0% | 100.0% / 100.0% |
| `doi` | 6 | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| **Core-3 All Right (T+A+Y)** | 26 | **96.2%** (25/26) | **100.0%** (26/26) | **100.0%** (26/26) |

## 4. Full `kaynaklar` (500 Real PDF Citations; Current NER trained on ~70%)

| Field | n | Current NER (Exact / Fuzzy85) | `citeparse-32m` FP32 (Exact / Fuzzy85) | `citeparse-32m` INT8 (Exact / Fuzzy85) |
|---|---:|---:|---:|---:|
| `title` | 498 | 98.6% / 99.2% | 99.0% / 99.6% | 97.4% / 99.0% |
| `authors` | 494 | 95.7% / 96.0% | 94.9% / 95.1% | 93.7% / 94.1% |
| `year` | 476 | 99.8% / 99.8% | 99.8% / 99.8% | 99.8% / 99.8% |
| `journal` | 457 | 93.7% / 95.0% | 87.7% / 92.1% | 89.1% / 93.2% |
| `volume` | 305 | 83.6% / 83.9% | 99.0% / 99.0% | 99.0% / 99.3% |
| `issue` | 201 | 9.5% / 10.0% | 99.5% / 100.0% | 100.0% / 100.0% |
| `pages` | 374 | 94.9% / 97.9% | 97.9% / 99.2% | 98.1% / 99.5% |
| `publisher` | 61 | 63.9% / 63.9% | 82.0% / 83.6% | 83.6% / 83.6% |
| `doi` | 81 | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| **Core-3 All Right (T+A+Y)** | 475 | **95.4%** (453/475) | **95.4%** (453/475) | **94.3%** (448/475) |
