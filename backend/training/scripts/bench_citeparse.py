"""Head-to-head benchmark: `hedwigai/citeparse-32m` vs current NER + Exclusion models.

Evaluates `hedwigai/citeparse-32m` (ONNX) against:
  1. Current bundled NER model (`backend/models/citation-ner-int8`) on field
     extraction accuracy over `backend/training/data/kaynaklar/labeled.jsonl`
     (both the strictly held-out `kaynaklar_test` split and all 500 citations).
  2. Current bundled Exclusion classifier (`backend/models/citation-exclusion-int8`)
     on reference kind (8-class) and binary exclude-vs-verify accuracy over the
     4 exclusion benchmark splits in `backend/training/exclusion/data/dataset/`.

Writes a detailed markdown report to
`backend/training/reports/citeparse_32m_eval_<timestamp>.md`.

Usage:
    .venv\\Scripts\\python.exe backend/training/scripts/bench_citeparse.py
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
from rapidfuzz import fuzz
from tokenizers import Tokenizer

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
BACKEND_ROOT = REPO_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from models.source import ParsedSource  # noqa: E402
from services import ner_extractor  # noqa: E402
from services.ner_model_manager import NerPipeline, _softmax  # noqa: E402
from backend.training.exclusion.evaluate_vs_sheet import (  # noqa: E402
    OnnxExclusionClassifier,
    apply_threshold,
    binary_metrics,
    load_split,
)
from backend.training.exclusion.schema import ID2LABEL, LABEL2ID  # noqa: E402
from backend.training.scripts.prepare_data import (  # noqa: E402
    RANDOM_SEED,
    SPLIT_RATIOS,
    load_kaynaklar,
    split_by_source_pdf,
)
from utils.doi_extractor import extract_arxiv_id, extract_doi  # noqa: E402
from utils.url_cleaner import clean_extracted_url  # noqa: E402

DEFAULT_CITEPARSE_DIR = REPO_ROOT / ".cache" / "citeparse-32m"
DEFAULT_CURRENT_NER_DIR = REPO_ROOT / "backend" / "models" / "citation-ner-int8"
DEFAULT_CURRENT_EXCL_DIR = REPO_ROOT / "backend" / "models" / "citation-exclusion-int8"
DEFAULT_KAYNAKLAR_JSONL = REPO_ROOT / "backend" / "training" / "data" / "kaynaklar" / "labeled.jsonl"
DEFAULT_EXCL_DATASET_DIR = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "dataset"
DEFAULT_REPORTS_DIR = REPO_ROOT / "backend" / "training" / "reports"
DEFAULT_APP_CACHE_DIR = Path(r"C:\Users\user\AppData\Roaming\atfi-memnu-app\output\cache")


# ---------------------------------------------------------------------------
# Model loaders (pure ONNX Runtime + tokenizers)
# ---------------------------------------------------------------------------


def load_current_ner_pipeline(model_dir: Path, threads: int = 1) -> NerPipeline:
    cfg = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
    id2label = {int(k): v for k, v in cfg["id2label"].items()}
    tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=512)
    onnx_file = sorted(model_dir.glob("*.onnx"))[0]
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    session = ort.InferenceSession(str(onnx_file), sess_options=opts, providers=["CPUExecutionProvider"])
    return NerPipeline(session, tokenizer, id2label)


class CiteparseOnnxPipeline:
    """Pure ONNX Runtime wrapper for `hedwigai/citeparse-32m`."""

    def __init__(self, model_dir: Path, threads: int = 1, max_length: int = 512) -> None:
        cfg = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
        self.id2label = {int(k): v for k, v in cfg["id2label"].items()}
        self.pad_id = int(cfg.get("pad_token_id", 50283))
        self.tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=max_length)
        onnx_file = model_dir / "onnx" / "model.onnx"
        if not onnx_file.exists():
            onnx_file = sorted(model_dir.rglob("*.onnx"))[0]
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(onnx_file), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._input_names = {i.name for i in self.session.get_inputs()}

    def predict_spans(self, text: str) -> list[dict[str, Any]]:
        """Return merged entity spans matching citeparse's own span-merging logic."""
        if not text or not text.strip():
            return []
        enc = self.tokenizer.encode(text)
        if not enc.ids:
            return []
        input_ids = np.array([enc.ids], dtype=np.int64)
        attention_mask = np.array([enc.attention_mask], dtype=np.int64)
        feeds: dict[str, Any] = {"input_ids": input_ids, "attention_mask": attention_mask}
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = np.zeros_like(input_ids)

        logits = self.session.run(None, feeds)[0][0]
        probs = _softmax(logits)
        label_ids = np.argmax(probs, axis=-1)
        scores = probs[np.arange(len(label_ids)), label_ids]

        spans: list[dict[str, Any]] = []
        for lid, sc, (a, b), sp in zip(label_ids, scores, enc.offsets, enc.special_tokens_mask):
            if sp or a == b:
                continue
            tag = self.id2label[int(lid)]
            if tag == "O":
                continue
            lab = tag[2:] if tag.startswith(("B-", "I-")) else tag
            if (
                spans
                and spans[-1]["entity_group"] == lab
                and (tag.startswith("I-") or not text[spans[-1]["end"] : a].strip())
                and a - spans[-1]["end"] <= 2
            ):
                spans[-1]["end"] = int(b)
                spans[-1]["_scores"].append(float(sc))
            else:
                spans.append({
                    "entity_group": lab,
                    "start": int(a),
                    "end": int(b),
                    "_scores": [float(sc)],
                })

        for sp in spans:
            sp["score"] = sum(sp["_scores"]) / len(sp["_scores"])
            sp["text"] = text[sp["start"] : sp["end"]]
            del sp["_scores"]
        return spans


def extract_parsed_citeparse(pipe: CiteparseOnnxPipeline, raw_text: str) -> tuple[ParsedSource, list[dict]]:
    """Map citeparse-32m spans to our app's `ParsedSource` using the same helpers as `ner_extractor`."""
    spans = pipe.predict_spans(raw_text)
    by_label: dict[str, list[dict]] = defaultdict(list)
    for sp in spans:
        by_label[sp["entity_group"]].append(sp)

    title = ner_extractor._best_merged_text(raw_text, by_label.get("TITLE", []))
    if title:
        title = title.strip(" ,;:").strip("\"“”'‘’").rstrip(".")
    authors = ner_extractor._parse_authors_from_raw(raw_text, by_label.get("AUTHOR", []))
    year = ner_extractor._parse_year(by_label.get("DATE", []), raw_text)
    journal = ner_extractor._best_merged_text(raw_text, by_label.get("CONTAINER", []))
    if journal:
        journal = journal.strip(" ,;:.()[]")
    publisher = ner_extractor._best_text(by_label.get("PUBLISHER", []))
    volume = ner_extractor._best_short_text(by_label.get("VOLUME", []), min_score=0.4)
    issue = ner_extractor._best_short_text(by_label.get("ISSUE", []), min_score=0.4)
    pages_raw = ner_extractor._best_short_text(by_label.get("PAGES", []), min_score=0.4)
    pages = (
        re.sub(r"\s+", "", pages_raw.replace("–", "-").replace("—", "-")).strip(".,;:")
        if pages_raw
        else None
    )
    isbn = ner_extractor._collect_short_codes(by_label.get("ISBN", []), min_score=0.4, limit=2)
    doi = ner_extractor._parse_doi(by_label.get("DOI", []), raw_text)
    arxiv_id = extract_arxiv_id(raw_text)
    url = ner_extractor._build_url(doi, arxiv_id, by_label.get("URL", []), raw_text)
    confidence = ner_extractor._compute_confidence(title, authors, year, doi, arxiv_id, journal)

    parsed = ParsedSource(
        raw_text=raw_text,
        title=title or "",
        authors=authors,
        year=year,
        url=url,
        journal=journal,
        volume=volume,
        issue=issue,
        pages=pages,
        publisher=publisher,
        issn=[],
        isbn=isbn,
        extraction_method="citeparse-32m",
        parse_confidence=confidence,
    )
    return parsed, spans


# ---------------------------------------------------------------------------
# Gold field extraction from `kaynaklar/labeled.jsonl` spans
# ---------------------------------------------------------------------------


def gold_fields_from_record(rec: dict) -> dict[str, Any]:
    text = rec["text"]
    by_label: dict[str, list[dict]] = defaultdict(list)
    for sp in rec["spans"]:
        by_label[sp["label"]].append({
            "text": text[sp["start"] : sp["end"]],
            "score": 1.0,
            "start": sp["start"],
            "end": sp["end"],
        })

    title = ner_extractor._best_merged_text(text, by_label.get("TITLE", []), min_score=0.0)
    authors = ner_extractor._parse_authors_from_raw(text, by_label.get("AUTHORS", []))
    year = ner_extractor._parse_year(by_label.get("PUBLICATION_YEAR", []), "") if by_label.get("PUBLICATION_YEAR") else None
    journal = ner_extractor._best_merged_text(text, by_label.get("JOURNAL", []), min_score=0.0)
    publisher = ner_extractor._best_text(by_label.get("PUBLISHER", []), min_score=0.0)
    volume = ner_extractor._best_short_text(by_label.get("VOLUME", []), min_score=0.0)
    issue = ner_extractor._best_short_text(by_label.get("ISSUE", []), min_score=0.0)
    pages = ner_extractor._parse_pages(by_label.get("PAGE_FIRST", []), by_label.get("PAGE_LAST", []))
    doi = None
    if by_label.get("DOI"):
        doi = extract_doi(by_label["DOI"][0]["text"]) or by_label["DOI"][0]["text"].strip()
    url = None
    if by_label.get("LINK_ONLINE_AVAILABILITY"):
        url = clean_extracted_url(by_label["LINK_ONLINE_AVAILABILITY"][0]["text"]) or by_label["LINK_ONLINE_AVAILABILITY"][0]["text"].strip()

    return {
        "title": title,
        "authors": authors,
        "authors_str": ", ".join(authors),
        "year": year,
        "journal": journal,
        "publisher": publisher,
        "volume": volume,
        "issue": issue,
        "pages": pages,
        "doi": doi,
        "url": url,
    }


def _norm_text(s: str | None) -> str:
    if not s:
        return ""
    s = s.lower().strip()
    s = re.sub(r"[\"'“”‘’`]", "", s)
    s = re.sub(r"[–—]", "-", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .,;:()[]")


def _norm_num(s: str | None) -> str:
    if not s:
        return ""
    s = s.lower().strip()
    s = re.sub(r"^(?:vol\.?|c\.?|cilt|no\.?|s\.?|ss\.?|pp?\.?)\s*", "", s)
    s = re.sub(r"[–—]", "-", s)
    s = re.sub(r"\s+", "", s)
    return s.strip(" .,;:()[]")


def evaluate_field_extraction(
    records: list[dict],
    current_ner: NerPipeline,
    citeparse: CiteparseOnnxPipeline,
) -> dict[str, Any]:
    """Compare current NER vs citeparse-32m on downstream field accuracy and char-span F1."""
    results: dict[str, dict[str, Any]] = {}

    # Shared label mapping for character-level F1:
    # Gold label -> (current_ner_label, citeparse_label)
    span_map = {
        "AUTHORS": ("AUTHORS", "AUTHOR"),
        "TITLE": ("TITLE", "TITLE"),
        "JOURNAL": ("JOURNAL", "CONTAINER"),
        "PUBLICATION_YEAR": ("PUBLICATION_YEAR", "DATE"),
        "VOLUME": ("VOLUME", "VOLUME"),
        "ISSUE": ("ISSUE", "ISSUE"),
        "PAGES": ("PAGES", "PAGES"),  # gold merges PAGE_FIRST + PAGE_LAST
        "PUBLISHER": ("PUBLISHER", "PUBLISHER"),
        "DOI": ("DOI", "DOI"),
        "URL": ("LINK_ONLINE_AVAILABILITY", "URL"),
    }

    per_record_diffs: list[dict[str, Any]] = []

    for model_name in ("current_ner_int8", "citeparse_32m"):
        field_stats: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        char_tp: Counter[str] = Counter()
        char_fp: Counter[str] = Counter()
        char_fn: Counter[str] = Counter()
        core3_ok = 0
        core3_total = 0
        downstream_ok = 0
        latencies_ms: list[float] = []

        for idx, rec in enumerate(records):
            text = rec["text"]
            gold = gold_fields_from_record(rec)

            t0 = time.perf_counter()
            if model_name == "current_ner_int8":
                raw_ents = current_ner(text)
                parsed = ner_extractor._extract(lambda _: raw_ents, text)
            else:
                parsed, raw_ents = extract_parsed_citeparse(citeparse, text)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            if parsed.title and parsed.authors and parsed.year and parsed.parse_confidence >= 0.3:
                downstream_ok += 1

            # --- Field-level scoring ---
            pred_map = {
                "title": parsed.title or None,
                "authors": ", ".join(parsed.authors) if parsed.authors else None,
                "year": parsed.year,
                "journal": parsed.journal,
                "publisher": parsed.publisher,
                "volume": parsed.volume,
                "issue": parsed.issue,
                "pages": parsed.pages,
                "doi": parsed.doi,
                "url": parsed.url,
            }
            gold_map = {
                "title": gold["title"],
                "authors": gold["authors_str"] or None,
                "year": gold["year"],
                "journal": gold["journal"],
                "publisher": gold["publisher"],
                "volume": gold["volume"],
                "issue": gold["issue"],
                "pages": gold["pages"],
                "doi": gold["doi"],
                "url": gold["url"],
            }

            rec_field_ok: dict[str, bool] = {}
            for fname in ("title", "authors", "year", "journal", "publisher", "volume", "issue", "pages", "doi"):
                g_val = gold_map[fname]
                p_val = pred_map[fname]
                if g_val is None:
                    if p_val is not None:
                        field_stats[fname]["fp_extra"] += 1
                    continue
                field_stats[fname]["gold_n"] += 1
                if p_val is None:
                    field_stats[fname]["missing"] += 1
                    rec_field_ok[fname] = False
                    continue

                if fname == "year":
                    exact = int(p_val) == int(g_val)
                    fuzzy_ok = exact
                elif fname in ("volume", "issue", "pages"):
                    gn, pn = _norm_num(str(g_val)), _norm_num(str(p_val))
                    exact = gn == pn
                    fuzzy_ok = exact or (gn in pn or pn in gn)
                elif fname == "doi":
                    gn = _norm_text(str(g_val)).removeprefix("https://doi.org/").removeprefix("http://dx.doi.org/")
                    pn = _norm_text(str(p_val)).removeprefix("https://doi.org/").removeprefix("http://dx.doi.org/")
                    exact = gn == pn
                    fuzzy_ok = exact
                else:
                    gn, pn = _norm_text(str(g_val)), _norm_text(str(p_val))
                    exact = gn == pn
                    fuzzy_ok = fuzz.ratio(gn, pn) >= 85.0

                if exact:
                    field_stats[fname]["exact"] += 1
                if fuzzy_ok:
                    field_stats[fname]["fuzzy85"] += 1
                rec_field_ok[fname] = fuzzy_ok

            if gold["title"] and gold["authors_str"] and gold["year"]:
                core3_total += 1
                if rec_field_ok.get("title") and rec_field_ok.get("authors") and rec_field_ok.get("year"):
                    core3_ok += 1

            # --- Character-set span F1 ---
            gold_chars: dict[str, set[int]] = defaultdict(set)
            for sp in rec["spans"]:
                lbl = sp["label"]
                canon = "PAGES" if lbl in ("PAGE_FIRST", "PAGE_LAST") else ("URL" if lbl == "LINK_ONLINE_AVAILABILITY" else lbl)
                if canon in span_map:
                    for c in range(sp["start"], sp["end"]):
                        if not text[c].isspace():
                            gold_chars[canon].add(c)

            pred_chars: dict[str, set[int]] = defaultdict(set)
            for ent in raw_ents:
                lbl = ent["entity_group"]
                for canon, (cur_l, cp_l) in span_map.items():
                    target = cur_l if model_name == "current_ner_int8" else cp_l
                    if model_name == "current_ner_int8" and canon == "PAGES" and lbl in ("PAGE_FIRST", "PAGE_LAST"):
                        match = True
                    else:
                        match = lbl == target
                    if match:
                        for c in range(ent["start"], ent["end"]):
                            if c < len(text) and not text[c].isspace():
                                pred_chars[canon].add(c)

            for canon in span_map:
                gc = gold_chars[canon]
                pc = pred_chars[canon]
                char_tp[canon] += len(gc & pc)
                char_fp[canon] += len(pc - gc)
                char_fn[canon] += len(gc - pc)

            if len(per_record_diffs) <= idx:
                per_record_diffs.append({"id": rec.get("id", str(idx)), "text": text, "gold": gold_map})
            per_record_diffs[idx][model_name] = {"pred": pred_map, "ok": rec_field_ok}

        char_f1 = {}
        tot_tp = tot_fp = tot_fn = 0
        for canon in span_map:
            tp, fp, fn = char_tp[canon], char_fp[canon], char_fn[canon]
            tot_tp += tp
            tot_fp += fp
            tot_fn += fn
            p = tp / max(1, tp + fp)
            r = tp / max(1, tp + fn)
            f1 = 2 * p * r / max(1e-12, p + r)
            char_f1[canon] = {"p": p, "r": r, "f1": f1, "support_chars": tp + fn}
        mp = tot_tp / max(1, tot_tp + tot_fp)
        mr = tot_tp / max(1, tot_tp + tot_fn)
        char_f1["MICRO_ALL"] = {"p": mp, "r": mr, "f1": 2 * mp * mr / max(1e-12, mp + mr), "support_chars": tot_tp + tot_fn}

        results[model_name] = {
            "n": len(records),
            "field_stats": {k: dict(v) for k, v in field_stats.items()},
            "char_f1": char_f1,
            "core3_ok": core3_ok,
            "core3_total": core3_total,
            "downstream_ok": downstream_ok,
            "latency_p50_ms": float(np.percentile(latencies_ms, 50)),
            "latency_p95_ms": float(np.percentile(latencies_ms, 95)),
            "latency_mean_ms": float(np.mean(latencies_ms)),
        }

    results["diffs"] = per_record_diffs
    return results


# ---------------------------------------------------------------------------
# Kind / Reference-Type Classification from citeparse-32m spans
# ---------------------------------------------------------------------------

_PREPRINT_RE = re.compile(
    r"\b(?:arxiv|biorxiv|medrxiv|chemrxiv|ssrn|research\s*square|preprint|techrxiv|engrxiv|eartharxiv|psyarxiv|osf\s*preprints|hal-\d+|10\.48550/arxiv)\b",
    re.IGNORECASE,
)
_PATENT_RE = re.compile(
    r"\b(?:patent|pat\.|us\s*\d{6,}|ep\s*\d{6,}|wo\s*\d{4}/\d+|tr\s*\d{4}\s*\d+)\b",
    re.IGNORECASE,
)
_THESIS_RE = re.compile(
    r"\b(?:thesis|dissertation|ph\.?d\.?\s*(?:thesis|dissertation)?|master'?s?\s*thesis|doctoral\s*dissertation|"
    r"doktora\s*tezi|yüksek\s*lisans\s*tezi|tıpta\s*uzmanlık|uzmanlık\s*tezi|bitirme\s*tezi|mezuniyet\s*tezi|tezi)\b",
    re.IGNORECASE,
)
_CONF_RE = re.compile(
    r"\b(?:proceedings|proc\.|conference|conf\.|symposium|symp\.|workshop|congress|kongre|kongresi|"
    r"sempozyum|sempozyumu|bildiri|bildiriler|bildirileri|colloquium|meeting|annual\s+meeting|"
    r"neurips|nips|icml|iclr|cvpr|iccv|eccv|acl|emnlp|naacl|coling|aaai|ijcai|kdd|sigir|sigmod|vldb|"
    r"icde|www|chi|uist|icra|iros|rss|icassp|interspeech|miccai|isbi|icip|icpr|bmvc|wacv|acmmm|"
    r"pmlr|ceur|lncs|lecture\s+notes\s+in\s+computer\s+science|findings\s+of\s+(?:acl|emnlp)|ieee\s+int)\b",
    re.IGNORECASE,
)
_CHAPTER_CUE_RE = re.compile(
    r"(?:\b(?:in:|in\s+[A-Z]|içinde|i̇çinde|chapter\s+\d+|ch\.\s*\d+|bölüm\s+\d+|ed\.|eds\.|editör|edited\s+by|handbook\s+of)\b)",
    re.IGNORECASE,
)
_STANDARD_REPORT_RE = re.compile(
    r"\b(?:iso\s*\d+|iec\s*\d+|astm|ts\s*\d+|tse\b|aoac|tüzük|tüzüğü|yönetmelik|yönetmeliği|kanun|kanunu|"
    r"tebliğ|tebliği|kodeks|kodeksi|mevzuat|resmi\s+gazete|technical\s+report|tech\.?\s*rep\.?|"
    r"working\s+paper|white\s+paper|who\b|fao\b|oecd\b|unesco\b|unicef\b|iarc\b|efsa\b|fda\b|epa\b|cdc\b|"
    r"tüik|tuik|tübitak|tubitak|bakanlığı|bakanligi|kurumu|müdürlüğü|manual|user'?s?\s+guide|software|dataset|database|v\d+\.\d+)\b",
    re.IGNORECASE,
)
_BOOK_PUBLISHER_RE = re.compile(
    r"\b(?:press|springer|wiley|elsevier|routledge|pearson|mcgraw|crc\s+press|academic\s+press|"
    r"mit\s+press|cambridge|oxford|yayınevi|yayınları|kitabevi|basımevi|matbaası|nobel|pegem|palme)\b",
    re.IGNORECASE,
)


def classify_kind_citeparse_builtin(spans: list[dict[str, Any]]) -> str:
    """Exact built-in BibTeX type heuristic from `citeparse/__main__.py`."""
    labs = {s["entity_group"] for s in spans}
    if "VOLUME" in labs or "ISSUE" in labs:
        return "journal_article"
    if "CONTAINER" in labs:
        return "conference"
    return "report_other"


def classify_kind_citeparse_enriched(raw_text: str, spans: list[dict[str, Any]]) -> str:
    """Enriched kind classifier combining citeparse-32m's 16 NER fields with structural/cue rules."""
    by: dict[str, list[str]] = defaultdict(list)
    for s in spans:
        by[s["entity_group"]].append(s["text"].strip())

    container = " ".join(by.get("CONTAINER", []))
    note = " ".join(by.get("NOTE", []))
    publisher = " ".join(by.get("PUBLISHER", []))
    identifier = " ".join(by.get("IDENTIFIER", []))
    doi = " ".join(by.get("DOI", []))
    url = " ".join(by.get("URL", []))
    title = " ".join(by.get("TITLE", []))
    has_vol = bool(by.get("VOLUME"))
    has_issue = bool(by.get("ISSUE"))
    has_pages = bool(by.get("PAGES"))
    has_editor = bool(by.get("EDITOR"))
    has_isbn = bool(by.get("ISBN"))
    has_edition = bool(by.get("EDITION"))
    has_container = bool(container.strip())
    has_publisher = bool(publisher.strip())
    has_location = bool(by.get("LOCATION"))

    meta_blob = " ".join([container, note, identifier, doi, url])
    full_meta = " ".join([container, note, publisher, identifier, doi, url])

    # 1. Preprint (very distinctive identifiers/venues)
    if _PREPRINT_RE.search(meta_blob) or _PREPRINT_RE.search(raw_text):
        return "preprint"

    # 2. Patent
    if _PATENT_RE.search(full_meta) or _PATENT_RE.search(raw_text):
        return "patent"

    # 3. Thesis
    if _THESIS_RE.search(full_meta) or _THESIS_RE.search(raw_text):
        return "thesis"

    # 4. Conference
    if _CONF_RE.search(container) or _CONF_RE.search(note):
        return "conference"

    # 5. Book chapter: explicit editor, or chapter cue + container, or publisher + container + pages without volume/issue
    if has_editor and has_container:
        return "book_chapter"
    if has_container and _CHAPTER_CUE_RE.search(raw_text) and not (has_vol and has_issue):
        return "book_chapter"
    if has_container and has_isbn:
        return "book_chapter"
    if has_container and has_publisher and _BOOK_PUBLISHER_RE.search(publisher) and not has_vol and not has_issue:
        return "book_chapter"

    # 6. Standards / reports / legislation / web / software (when no journal volume/issue)
    if not has_vol and not has_issue:
        if _STANDARD_REPORT_RE.search(full_meta) or _STANDARD_REPORT_RE.search(title):
            return "report_other"

    # 7. Book: ISBN / Edition without container, or Publisher/Location without container & without vol/issue
    if not has_container:
        if has_isbn or has_edition:
            return "book"
        if (has_publisher or has_location) and not has_vol and not has_issue:
            if _STANDARD_REPORT_RE.search(raw_text):
                return "report_other"
            return "book"

    # 8. Journal article: has container and (volume or issue or pages)
    if has_container and (has_vol or has_issue or has_pages):
        return "journal_article"

    # Remaining container-only (e.g. journal without vol/issue like "IEEE TPAMI")
    if has_container:
        if _STANDARD_REPORT_RE.search(container):
            return "report_other"
        return "journal_article"

    return "report_other"


def _pure_classification_report(
    y_true: np.ndarray, y_pred: np.ndarray, labels: list[int], target_names: list[str]
) -> tuple[float, str]:
    """Pure-numpy replacement for sklearn.metrics.classification_report + macro F1."""
    rows: list[str] = []
    f1s: list[float] = []
    precs: list[float] = []
    recs: list[float] = []
    sups: list[int] = []
    header = f"{'':>18s} {'precision':>9s} {'recall':>9s} {'f1-score':>9s} {'support':>9s}"
    rows.append(header)
    rows.append("")
    for lid, name in zip(labels, target_names):
        tp = int(np.sum((y_true == lid) & (y_pred == lid)))
        fp = int(np.sum((y_true != lid) & (y_pred == lid)))
        fn = int(np.sum((y_true == lid) & (y_pred != lid)))
        sup = tp + fn
        p = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        r = tp / sup if sup > 0 else 0.0
        f1 = 2 * p * r / (p + r) if (p + r) > 0 else 0.0
        precs.append(p)
        recs.append(r)
        f1s.append(f1)
        sups.append(sup)
        rows.append(f"{name:>18s} {p:9.3f} {r:9.3f} {f1:9.3f} {sup:9d}")
    tot = int(len(y_true))
    acc = float(np.mean(y_true == y_pred)) if tot else 0.0
    mp = float(np.mean(precs)) if precs else 0.0
    mr = float(np.mean(recs)) if recs else 0.0
    mf1 = float(np.mean(f1s)) if f1s else 0.0
    w_tot = max(1, sum(sups))
    wp = sum(p * s for p, s in zip(precs, sups)) / w_tot
    wr = sum(r * s for r, s in zip(recs, sups)) / w_tot
    wf1 = sum(f * s for f, s in zip(f1s, sups)) / w_tot
    rows.append("")
    rows.append(f"{'accuracy':>18s} {'':>9s} {'':>9s} {acc:9.3f} {tot:9d}")
    rows.append(f"{'macro avg':>18s} {mp:9.3f} {mr:9.3f} {mf1:9.3f} {tot:9d}")
    rows.append(f"{'weighted avg':>18s} {wp:9.3f} {wr:9.3f} {wf1:9.3f} {tot:9d}")
    return mf1, "\n".join(rows)


def evaluate_kind_classification(
    dataset_dir: Path,
    excl_clf: OnnxExclusionClassifier,
    citeparse: CiteparseOnnxPipeline,
) -> dict[str, Any]:
    splits = {
        "kaynaklar_test (Real PDFs, held-out)": dataset_dir / "kaynaklar_test.jsonl",
        "unseen_inst_test (Unseen TR/Intl Orgs & Standards)": dataset_dir / "unseen_inst_test.jsonl",
        "hard_negatives_test (Journal Articles w/ Sheet Words)": dataset_dir / "hard_negatives_test.jsonl",
        "test (Combined Stratified Test)": dataset_dir / "test.jsonl",
    }

    out: dict[str, Any] = {}
    for split_name, path in splits.items():
        texts, y_true = load_split(path)

        # Current exclusion model
        ml_probs = excl_clf.predict_proba(texts)
        ml_cls, ml_excl = apply_threshold(ml_probs, excl_clf.default_threshold)

        # citeparse-32m spans (once per text)
        cp_builtin_cls = np.zeros(len(texts), dtype=np.int64)
        cp_enriched_cls = np.zeros(len(texts), dtype=np.int64)
        for i, t in enumerate(texts):
            spans = citeparse.predict_spans(t)
            cp_builtin_cls[i] = LABEL2ID[classify_kind_citeparse_builtin(spans)]
            cp_enriched_cls[i] = LABEL2ID[classify_kind_citeparse_enriched(t, spans)]

        cp_builtin_excl = (cp_builtin_cls != 0).astype(np.int64)
        cp_enriched_excl = (cp_enriched_cls != 0).astype(np.int64)

        split_res: dict[str, Any] = {"n": len(texts), "systems": {}}
        for sys_name, p_cls, p_excl in [
            ("Current Exclusion ONNX (E5-small)", ml_cls, ml_excl),
            ("citeparse-32m (built-in BibTeX rule)", cp_builtin_cls, cp_builtin_excl),
            ("citeparse-32m (enriched field+cue rules)", cp_enriched_cls, cp_enriched_excl),
        ]:
            bm = binary_metrics(y_true, p_excl)
            acc_8 = float(np.mean(y_true == p_cls))
            present = sorted(set(y_true.tolist()) | set(p_cls.tolist()))
            macro_f1, cls_rep = _pure_classification_report(
                y_true, p_cls, present, [ID2LABEL[i] for i in present]
            )
            split_res["systems"][sys_name] = {
                "binary": bm,
                "macro_f1": macro_f1,
                "acc_8": acc_8,
                "report": cls_rep,
            }
        out[split_name] = split_res
    return out


def _map_db_doc_type(doc_type: str | None) -> str | None:
    if not doc_type:
        return None
    dt = doc_type.lower().strip()
    if any(k in dt for k in ("journal-article", "journal article", "research-article", "article", "review")):
        return "journal_article"
    if "proceedings" in dt or "conference" in dt:
        return "conference"
    if "book-chapter" in dt or "chapter" in dt:
        return "book_chapter"
    if "book" in dt:
        return "book"
    if "dissertation" in dt or "thesis" in dt:
        return "thesis"
    if "preprint" in dt:
        return "preprint"
    if "patent" in dt:
        return "patent"
    if any(k in dt for k in ("dataset", "report", "standard", "software", "other")):
        return "report_other"
    return None


def _surname_overlap(pred_authors: list[str], gold_authors: list[str]) -> float:
    """Author match score using the app's own `author_score` matcher."""
    from services.author_matcher import author_score

    if not gold_authors:
        return 1.0
    if not pred_authors:
        return 0.0
    return float(author_score(pred_authors, gold_authors))


def evaluate_app_cache(
    cache_dir: Path,
    current_ner: NerPipeline,
    citeparse: CiteparseOnnxPipeline,
    excl_clf: OnnxExclusionClassifier,
) -> dict[str, Any] | None:
    """Evaluate field extraction & document-type accuracy on real cached app verification results."""
    if not cache_dir.exists():
        return None

    items: list[dict[str, Any]] = []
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
            items.append({"id": sid, "text": sources[sid], "gold": best})

    if not items:
        return None

    field_results: dict[str, dict[str, Any]] = {}
    for model_name in ("current_ner_int8", "citeparse_32m"):
        stats: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        core3_ok = 0
        core3_tot = 0
        for it in items:
            text = it["text"]
            gold = it["gold"]
            if model_name == "current_ner_int8":
                raw_ents = current_ner(text)
                parsed = ner_extractor._extract(lambda _: raw_ents, text)
            else:
                parsed, _ = extract_parsed_citeparse(citeparse, text)

            # Title
            t_ok = False
            if gold.get("title"):
                stats["title"]["n"] += 1
                if parsed.title:
                    sim = fuzz.ratio(_norm_text(parsed.title), _norm_text(gold["title"]))
                    if sim >= 85.0:
                        stats["title"]["ok85"] += 1
                        t_ok = True
                    if sim >= 95.0:
                        stats["title"]["ok95"] += 1

            # Authors (using app's own author_matcher!)
            a_ok = False
            if gold.get("authors"):
                stats["authors"]["n"] += 1
                am = _surname_overlap(parsed.authors, gold["authors"])
                if am >= 0.7:
                    stats["authors"]["ok85"] += 1
                    a_ok = True
                if am >= 0.95:
                    stats["authors"]["ok95"] += 1

            # Year
            y_ok = False
            if gold.get("year"):
                stats["year"]["n"] += 1
                if parsed.year and int(parsed.year) == int(gold["year"]):
                    stats["year"]["ok85"] += 1
                    stats["year"]["ok95"] += 1
                    y_ok = True

            # Journal
            if gold.get("journal"):
                stats["journal"]["n"] += 1
                if parsed.journal:
                    sim = fuzz.partial_ratio(_norm_text(parsed.journal), _norm_text(gold["journal"]))
                    if sim >= 80.0:
                        stats["journal"]["ok85"] += 1
                    if fuzz.ratio(_norm_text(parsed.journal), _norm_text(gold["journal"])) >= 85.0:
                        stats["journal"]["ok95"] += 1

            # DOI
            if gold.get("doi") and extract_doi(text):
                stats["doi"]["n"] += 1
                if parsed.doi and _norm_text(parsed.doi) == _norm_text(gold["doi"]):
                    stats["doi"]["ok85"] += 1
                    stats["doi"]["ok95"] += 1

            if gold.get("title") and gold.get("authors") and gold.get("year"):
                core3_tot += 1
                if t_ok and a_ok and y_ok:
                    core3_ok += 1

        field_results[model_name] = {
            "n": len(items),
            "stats": {k: dict(v) for k, v in stats.items()},
            "core3_ok": core3_ok,
            "core3_tot": core3_tot,
        }

    # Document-type (kind) accuracy on cached items that have a mapped `document_type`
    typed_items = []
    for it in items:
        mapped = _map_db_doc_type(it["gold"].get("document_type"))
        if mapped:
            typed_items.append((it["text"], LABEL2ID[mapped]))

    kind_cache_res = None
    if typed_items:
        t_texts = [x[0] for x in typed_items]
        y_true = np.array([x[1] for x in typed_items], dtype=np.int64)
        ml_probs = excl_clf.predict_proba(t_texts)
        ml_cls, ml_excl = apply_threshold(ml_probs, excl_clf.default_threshold)
        cp_b_cls = np.zeros(len(t_texts), dtype=np.int64)
        cp_e_cls = np.zeros(len(t_texts), dtype=np.int64)
        for i, t in enumerate(t_texts):
            sp = citeparse.predict_spans(t)
            cp_b_cls[i] = LABEL2ID[classify_kind_citeparse_builtin(sp)]
            cp_e_cls[i] = LABEL2ID[classify_kind_citeparse_enriched(t, sp)]

        kind_cache_res = {"n": len(t_texts), "systems": {}}
        for sys_name, p_cls, p_excl in [
            ("Current Exclusion ONNX (E5-small)", ml_cls, ml_excl),
            ("citeparse-32m (built-in BibTeX rule)", cp_b_cls, (cp_b_cls != 0).astype(np.int64)),
            ("citeparse-32m (enriched field+cue rules)", cp_e_cls, (cp_e_cls != 0).astype(np.int64)),
        ]:
            bm = binary_metrics(y_true, p_excl)
            present = sorted(set(y_true.tolist()) | set(p_cls.tolist()))
            mf1, rep = _pure_classification_report(
                y_true, p_cls, present, [ID2LABEL[i] for i in present]
            )
            kind_cache_res["systems"][sys_name] = {
                "binary": bm,
                "acc_8": float(np.mean(y_true == p_cls)),
                "macro_f1": mf1,
                "report": rep,
            }

    return {"n": len(items), "fields": field_results, "kind": kind_cache_res}


# ---------------------------------------------------------------------------
# Report formatting
# ---------------------------------------------------------------------------


def dir_size_mb(path: Path) -> float:
    return sum(
        f.stat().st_size
        for f in path.rglob("*")
        if f.is_file() and ".cache" not in f.relative_to(path).parts
    ) / (1024 * 1024)


def format_field_table(res: dict[str, Any]) -> list[str]:
    lines = [
        "| Field | Support (n) | Current NER Exact | citeparse-32m Exact | Current NER Fuzzy>=85 | citeparse-32m Fuzzy>=85 | Current NER Char-F1 | citeparse-32m Char-F1 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    field_to_canon = {
        "title": "TITLE",
        "authors": "AUTHORS",
        "year": "PUBLICATION_YEAR",
        "journal": "JOURNAL",
        "volume": "VOLUME",
        "issue": "ISSUE",
        "pages": "PAGES",
        "publisher": "PUBLISHER",
        "doi": "DOI",
    }
    cur = res["current_ner_int8"]
    cp = res["citeparse_32m"]
    for fname, canon in field_to_canon.items():
        cs = cur["field_stats"].get(fname, {})
        ps = cp["field_stats"].get(fname, {})
        n = cs.get("gold_n", 0)
        if n == 0:
            continue
        c_ex = cs.get("exact", 0) / n
        p_ex = ps.get("exact", 0) / n
        c_fz = cs.get("fuzzy85", 0) / n
        p_fz = ps.get("fuzzy85", 0) / n
        c_f1 = cur["char_f1"][canon]["f1"]
        p_f1 = cp["char_f1"][canon]["f1"]
        lines.append(
            f"| `{fname}` | {n} | {c_ex:.1%} | {p_ex:.1%} | {c_fz:.1%} | {p_fz:.1%} | {c_f1:.3f} | {p_f1:.3f} |"
        )
    lines.append(
        f"| **Micro Char-F1 (all fields)** | {cur['n']} refs | — | — | — | — | "
        f"**{cur['char_f1']['MICRO_ALL']['f1']:.3f}** | **{cp['char_f1']['MICRO_ALL']['f1']:.3f}** |"
    )
    lines.append(
        f"| **Core-3 All Right (Title+Authors+Year)** | {cur['core3_total']} refs | — | — | "
        f"**{cur['core3_ok']/max(1,cur['core3_total']):.1%}** ({cur['core3_ok']}/{cur['core3_total']}) | "
        f"**{cp['core3_ok']/max(1,cp['core3_total']):.1%}** ({cp['core3_ok']}/{cp['core3_total']}) | — | — |"
    )
    lines.append(
        f"| **Downstream OK (non-empty T+A+Y, conf>=0.3)** | {cur['n']} refs | — | — | "
        f"{cur['downstream_ok']/max(1,cur['n']):.1%} | {cp['downstream_ok']/max(1,cp['n']):.1%} | — | — |"
    )
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--citeparse-dir", type=Path, default=DEFAULT_CITEPARSE_DIR)
    parser.add_argument("--current-ner-dir", type=Path, default=DEFAULT_CURRENT_NER_DIR)
    parser.add_argument("--current-excl-dir", type=Path, default=DEFAULT_CURRENT_EXCL_DIR)
    parser.add_argument("--kaynaklar-jsonl", type=Path, default=DEFAULT_KAYNAKLAR_JSONL)
    parser.add_argument("--excl-dataset-dir", type=Path, default=DEFAULT_EXCL_DATASET_DIR)
    parser.add_argument("--app-cache-dir", type=Path, default=DEFAULT_APP_CACHE_DIR)
    parser.add_argument("--reports-dir", type=Path, default=DEFAULT_REPORTS_DIR)
    args = parser.parse_args()

    print("Loading models...", flush=True)
    t0 = time.perf_counter()
    current_ner = load_current_ner_pipeline(args.current_ner_dir, threads=1)
    citeparse = CiteparseOnnxPipeline(args.citeparse_dir, threads=1)
    excl_clf = OnnxExclusionClassifier(args.current_excl_dir)
    print(f"Loaded all 3 ONNX models in {time.perf_counter() - t0:.2f}s", flush=True)

    # 1. Load kaynaklar & reconstruct exact held-out test split
    all_records = load_kaynaklar(args.kaynaklar_jsonl)
    _, _, test_records = split_by_source_pdf(all_records, SPLIT_RATIOS, RANDOM_SEED)
    print(f"Loaded kaynaklar: {len(all_records)} total, {len(test_records)} held-out test", flush=True)

    # Warmup
    _ = current_ner(test_records[0]["text"])
    _ = citeparse.predict_spans(test_records[0]["text"])

    print("Evaluating field extraction on held-out kaynaklar_test...", flush=True)
    ner_test_res = evaluate_field_extraction(test_records, current_ner, citeparse)
    print("Evaluating field extraction on all 500 kaynaklar citations...", flush=True)
    ner_all_res = evaluate_field_extraction(all_records, current_ner, citeparse)

    print("Evaluating kind/exclusion classification across 4 splits...", flush=True)
    kind_res = evaluate_kind_classification(args.excl_dataset_dir, excl_clf, citeparse)

    print(f"Evaluating on real app cache ({args.app_cache_dir})...", flush=True)
    cache_res = evaluate_app_cache(args.app_cache_dir, current_ner, citeparse, excl_clf)

    # Disk footprints
    ner_mb = dir_size_mb(args.current_ner_dir)
    excl_mb = dir_size_mb(args.current_excl_dir)
    cp_mb = dir_size_mb(args.citeparse_dir)

    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines: list[str] = [
        f"# `hedwigai/citeparse-32m` vs Current NER + Exclusion Models ({now})",
        "",
        "## Model Footprint & CPU Latency (1 thread)",
        "",
        "| Model | Disk Size | Single-ref p50 | Single-ref p95 | Mean |",
        "|---|---:|---:|---:|---:|",
        f"| Current NER (`citation-ner-int8`, RoBERTa INT8) | {ner_mb:.2f} MB | {ner_test_res['current_ner_int8']['latency_p50_ms']:.1f} ms | {ner_test_res['current_ner_int8']['latency_p95_ms']:.1f} ms | {ner_test_res['current_ner_int8']['latency_mean_ms']:.1f} ms |",
        f"| Current Exclusion (`citation-exclusion-int8`, E5-small INT8) | {excl_mb:.2f} MB | — | — | — |",
        f"| **Current Combined (NER + Exclusion)** | **{ner_mb + excl_mb:.2f} MB** | — | — | — |",
        f"| Candidate `hedwigai/citeparse-32m` (ModernBERT-32M FP32 ONNX) | **{cp_mb:.2f} MB** | **{ner_test_res['citeparse_32m']['latency_p50_ms']:.1f} ms** | **{ner_test_res['citeparse_32m']['latency_p95_ms']:.1f} ms** | **{ner_test_res['citeparse_32m']['latency_mean_ms']:.1f} ms** |",
        "",
        "## 1. Field Extraction Accuracy — Held-Out `kaynaklar_test` (Zero PDF Overlap, Fair Comparison)",
        "",
        f"Evaluated on `{len(test_records)}` held-out real PDF citations (never seen during fine-tuning of `citation-ner-int8`).",
        "",
        *format_field_table(ner_test_res),
        "",
        "## 2. Field Extraction Accuracy — Full `kaynaklar` (`500` Real PDF Citations)",
        "",
        "Note: `citation-ner-int8` was fine-tuned on ~70% of these PDFs, while `citeparse-32m` is zero-shot.",
        "",
        *format_field_table(ner_all_res),
        "",
    ]

    # Qualitative diffs on held-out kaynaklar_test
    cp_wins = []
    cur_wins = []
    for d in ner_test_res["diffs"]:
        c_ok = d["current_ner_int8"]["ok"]
        p_ok = d["citeparse_32m"]["ok"]
        c_score = sum(1 for k in ("title", "authors", "year", "journal") if c_ok.get(k))
        p_score = sum(1 for k in ("title", "authors", "year", "journal") if p_ok.get(k))
        if p_score > c_score:
            cp_wins.append((d, c_score, p_score))
        elif c_score > p_score:
            cur_wins.append((d, c_score, p_score))

    lines.append(f"### Qualitative Field Diffs on Held-Out `kaynaklar_test` (`citeparse-32m` wins: {len(cp_wins)}, Current NER wins: {len(cur_wins)})")
    lines.append("")
    lines.append("#### Where `citeparse-32m` beat Current NER (up to 8 examples)")
    for d, cs, ps in cp_wins[:8]:
        lines.append(f"- **`{d['id']}`** (score {cs} -> {ps}): `{d['text'][:150]}`")
        for f in ("title", "authors", "journal", "year"):
            if d["citeparse_32m"]["ok"].get(f) and not d["current_ner_int8"]["ok"].get(f):
                lines.append(
                    f"  - `{f}`: gold=`{d['gold'][f]}` | cur=`{d['current_ner_int8']['pred'][f]}` | citeparse=`{d['citeparse_32m']['pred'][f]}`"
                )
    lines.append("")
    lines.append("#### Where Current NER beat `citeparse-32m` (up to 8 examples)")
    for d, cs, ps in cur_wins[:8]:
        lines.append(f"- **`{d['id']}`** (score {cs} -> {ps}): `{d['text'][:150]}`")
        for f in ("title", "authors", "journal", "year"):
            if d["current_ner_int8"]["ok"].get(f) and not d["citeparse_32m"]["ok"].get(f):
                lines.append(
                    f"  - `{f}`: gold=`{d['gold'][f]}` | cur=`{d['current_ner_int8']['pred'][f]}` | citeparse=`{d['citeparse_32m']['pred'][f]}`"
                )
    lines.append("")

    # 3. Kind / Exclusion classification
    lines.append("## 3. Kind (Reference Type) & Exclusion Accuracy")
    lines.append("")
    lines.append(
        "`hedwigai/citeparse-32m` is a pure token-classification (NER) model with **no native reference-kind head**. "
        "Below we compare our current 8-class Exclusion ONNX classifier against: "
        "(a) `citeparse`'s built-in BibTeX rule (`volume`/`issue` -> `journal_article`, `container` -> `conference`, else `report_other`), and "
        "(b) an enriched field+cue classifier built on top of `citeparse-32m`'s extracted spans."
    )
    lines.append("")
    lines.append(
        "| Benchmark Split | System | Exclude Precision | Exclude Recall | Exclude F1 | Journal False-Excl Rate | 8-Class Accuracy | 8-Class Macro-F1 |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for split_name, sres in kind_res.items():
        for sys_name, m in sres["systems"].items():
            bm = m["binary"]
            jfe = f"{bm['journal_false_excl']:.1%}" if not np.isnan(bm["journal_false_excl"]) else "—"
            lines.append(
                f"| {split_name} | {sys_name} | {bm['precision']:.3f} | {bm['recall']:.3f} | {bm['f1']:.3f} | {jfe} | {m['acc_8']:.3f} | {m['macro_f1']:.3f} |"
            )

    lines.append("")
    lines.append("### Per-Class 8-Way Kind Report on `kaynaklar_test` (Real PDFs, held-out)")
    lines.append("")
    k_split = kind_res["kaynaklar_test (Real PDFs, held-out)"]
    for sys_name, m in k_split["systems"].items():
        lines.append(f"#### {sys_name}")
        lines.append("```")
        lines.append(m["report"].rstrip())
        lines.append("```")
        lines.append("")

    lines.append("### Per-Class 8-Way Kind Report on `test` (Combined Stratified Test, n=1417)")
    lines.append("")
    t_split = kind_res["test (Combined Stratified Test)"]
    for sys_name, m in t_split["systems"].items():
        lines.append(f"#### {sys_name}")
        lines.append("```")
        lines.append(m["report"].rstrip())
        lines.append("```")
        lines.append("")

    # 4. Real App Verification Cache Evaluation
    if cache_res:
        lines.append(f"## 4. Real App Verification Cache Evaluation (`{cache_res['n']}` High-Confidence Verified Citations)")
        lines.append("")
        lines.append(
            "Scored directly against real verified database records (OpenAIRE, Crossref, OpenAlex, Google Scholar, TRDizin, PubMed, Open Library) "
            "from `atfi-memnu-app/output/cache` (unseen by both models during training)."
        )
        lines.append("")
        lines.append("### A. Field Extraction vs Verified Database Ground Truth")
        lines.append("")
        lines.append("| Field | Support (n) | Current NER Match | citeparse-32m Match | Current NER Strict | citeparse-32m Strict |")
        lines.append("|---|---:|---:|---:|---:|---:|")
        cf = cache_res["fields"]["current_ner_int8"]
        pf = cache_res["fields"]["citeparse_32m"]
        for fname in ("title", "authors", "year", "journal", "doi"):
            cs = cf["stats"].get(fname, {})
            ps = pf["stats"].get(fname, {})
            n = cs.get("n", 0)
            if not n:
                continue
            lines.append(
                f"| `{fname}` | {n} | {cs.get('ok85', 0)/n:.1%} | {ps.get('ok85', 0)/n:.1%} | {cs.get('ok95', 0)/n:.1%} | {ps.get('ok95', 0)/n:.1%} |"
            )
        lines.append(
            f"| **Core-3 All Right (Title+Authors+Year)** | {cf['core3_tot']} | "
            f"**{cf['core3_ok']/max(1,cf['core3_tot']):.1%}** ({cf['core3_ok']}/{cf['core3_tot']}) | "
            f"**{pf['core3_ok']/max(1,pf['core3_tot']):.1%}** ({pf['core3_ok']}/{pf['core3_tot']}) | — | — |"
        )
        lines.append("")

        if cache_res["kind"]:
            kc = cache_res["kind"]
            lines.append(f"### B. Kind Classification vs Verified Database `document_type` (n={kc['n']})")
            lines.append("")
            lines.append("| System | Exclude Precision | Exclude Recall | Exclude F1 | Journal False-Excl Rate | Multi-Class Accuracy | Macro-F1 |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|")
            for sys_name, m in kc["systems"].items():
                bm = m["binary"]
                jfe = f"{bm['journal_false_excl']:.1%}" if not np.isnan(bm["journal_false_excl"]) else "—"
                lines.append(
                    f"| {sys_name} | {bm['precision']:.3f} | {bm['recall']:.3f} | {bm['f1']:.3f} | {jfe} | {m['acc_8']:.3f} | {m['macro_f1']:.3f} |"
                )
            lines.append("")

    report_text = "\n".join(lines)
    args.reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = args.reports_dir / f"citeparse_32m_eval_{now}.md"
    report_path.write_text(report_text, encoding="utf-8")
    print(f"\nSaved report to {report_path}")
    print("\n" + "=" * 80)
    print(report_text[:6000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
