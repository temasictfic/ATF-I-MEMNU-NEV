"""Generate and validate reference-type ground-truth labels for `data/kaynaklar/labeled.jsonl`.

Reads the 500 real PDF references from `backend/training/data/kaynaklar/labeled.jsonl`,
applies audited ground-truth annotations (with explicit ID overrides for every
non-trivial / ambiguous citation inspected by hand), validates every record against
the 8-class schema, and writes `backend/training/exclusion/data/kaynaklar_types.jsonl`.

Usage:
    python -m backend.training.exclusion.label_kaynaklar
    python -m backend.training.exclusion.label_kaynaklar --verify
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

try:
    from backend.training.exclusion.schema import (
        LABELS,
        clean_citation_text,
        validate_record,
    )
except ModuleNotFoundError:
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from backend.training.exclusion.schema import (
        LABELS,
        clean_citation_text,
        validate_record,
    )

DEFAULT_INPUT = Path("backend/training/data/kaynaklar/labeled.jsonl")
DEFAULT_OUTPUT = Path("backend/training/exclusion/data/kaynaklar_types.jsonl")

# Hand-audited overrides for all books, book chapters, reports/standards/websites,
# NeurIPS/SPIE/LNCS conferences without literal "Conference"/"Proceeding", and
# published journal articles carrying arXiv DOIs or "Report"/"Software" in title/journal.
AUDITED_OVERRIDES: dict[str, str] = {
    # Journal articles with missing/quirky venues or arXiv DOIs
    "148_ref_0017": "journal_article",  # Applied Sciences (MDPI)
    "148_ref_0018": "journal_article",  # Clinical Oral Implants Research (10.1111/clr.14307)
    "149_ref_0016": "journal_article",  # JMLR with arXiv DOI
    "149_ref_0017": "journal_article",  # IEEE TIFS with arXiv DOI
    "149_ref_0042": "journal_article",  # IEEE TPAMI with arXiv DOI
    "150_ref_0024": "journal_article",  # Journal of Systems and Software
    "150_ref_0066": "journal_article",  # IEEE Transactions on Software Engineering
    "155_ref_0010": "journal_article",  # Scientific Reports
    "156_ref_0001": "journal_article",  # IEEE Transactions on Software Engineering
    "156_ref_0015": "journal_article",  # Psychology & Marketing (Wiley)
    "156_ref_0060": "journal_article",  # Scientific Reports
    "157_ref_0018": "journal_article",  # Communications of the ACM
    "158_ref_0009": "journal_article",  # JAMA
    "158_ref_0055": "journal_article",  # Scientific Reports
    "161_ref_0015": "journal_article",  # Public Policy & Aging Report (Oxford journal)
    "161_ref_0023": "journal_article",  # Scientific Reports
    "161_ref_0045": "journal_article",  # NeuroImage (MRtrix3 paper)
    # Preprints
    "150_ref_0003": "preprint",  # SSRN 4807531
    # Conferences (NeurIPS, SPIE, LNCS, workshops, symposia)
    "149_ref_0018": "conference",  # ICLR 2022 with arXiv DOI
    "149_ref_0038": "conference",  # NeurIPS
    "149_ref_0044": "conference",  # ECCV
    "149_ref_0046": "conference",  # ECCV with arXiv DOI
    "149_ref_0051": "conference",  # ICML (PMLR) with arXiv DOI
    "149_ref_0053": "conference",  # CVPR with arXiv DOI
    "150_ref_0005": "conference",  # Turkish National Mathematics Symposium
    "150_ref_0030": "conference",  # SPIE proceedings
    "150_ref_0040": "conference",  # NeurIPS 36
    "150_ref_0061": "conference",  # NeurIPS 35
    "151_ref_0024": "conference",  # SPIE 83902J
    "151_ref_0034": "conference",  # NeurIPS 27
    "156_ref_0052": "conference",  # Springer LNCS
    "159_ref_0024": "conference",  # International Workshop on Applications of Medical AI
    # Books
    "150_ref_0014": "book",  # Chazal et al., Springer
    "150_ref_0020": "book",  # Edelsbrunner & Harer, AMS
    "150_ref_0027": "book",  # Hatcher, Algebraic Topology, Cambridge Univ Press
    "150_ref_0028": "book",  # Hatcher, Algebraic Topology, Cambridge Univ Press
    "150_ref_0049": "book",  # Nisbet et al., Handbook of Statistical Analysis, Elsevier
    "150_ref_0054": "book",  # Rotman, Introduction to Algebraic Topology, Springer
    "150_ref_0059": "book",  # Spanier, Algebraic Topology, Springer
    "150_ref_0069": "book",  # Zhou, Machine Learning, Springer Nature (978-...)
    "151_ref_0000": "book",  # Bajaj & Abraham Eds., Springer
    "151_ref_0037": "book",  # Pettorelli, Oxford University Press
    "158_ref_0008": "book",  # APA DSM, 1980
    "158_ref_0013": "book",  # APA DSM, 2013
    "161_ref_0012": "book",  # Edelsbrunner & Harer, AMS
    # Book chapters
    "150_ref_0009": "book_chapter",  # Handbook of Iris Recognition, Springer (_1)
    "150_ref_0012": "book_chapter",  # In Nanoinformatics, Springer
    "150_ref_0017": "book_chapter",  # In The essential guide to image processing, Elsevier
    "150_ref_0034": "book_chapter",  # In Computer vision metrics: Textbook edition, Springer
    "150_ref_0052": "book_chapter",  # In Encyclopedia of computer science
    "150_ref_0062": "book_chapter",  # In Higher-order systems, Springer
    "151_ref_0016": "book_chapter",  # ch. 5 in Hyperspectral Remote Sensing, SPIE Press
    "151_ref_0046": "book_chapter",  # chapter 14 in Hyperspectral Remote Sensing, SPIE Press
    "156_ref_0008": "book_chapter",  # Ch. 10 In: Food Analysis, Springer
    "156_ref_0039": "book_chapter",  # Chapter in book: Regulatory Toxicology
    "158_ref_0017": "book_chapter",  # in AI in mental health, IGI Global
    "161_ref_0034": "book_chapter",  # Genetics and Neurodegenerative Diseases içinde, Springer
    # Thesis / Dissertation
    "158_ref_0031": "thesis",  # Turkish clinical thesis (no journal/venue)
    # Reports, standards, regulations, datasets, software, websites
    "149_ref_0008": "report_other",  # CVAT tool website
    "149_ref_0052": "report_other",  # Tufts Face Database
    "150_ref_0006": "report_other",  # CASIA iris image database
    "151_ref_0007": "report_other",  # NASA dataset [Online]
    "151_ref_0008": "report_other",  # Sentinel-2 Mission [Online]
    "151_ref_0012": "report_other",  # Wyvern Inc. product page [Online]
    "151_ref_0013": "report_other",  # Kuva Space official website [Online]
    "154_ref_0012": "report_other",  # Clinic webpage
    "155_ref_0011": "report_other",  # OKSI AI product webpage
    "155_ref_0027": "report_other",  # Medium blog post
    "156_ref_0003": "report_other",  # AOAC Official Method
    "156_ref_0004": "report_other",  # AOAC Official Methods
    "156_ref_0005": "report_other",  # AOAC Official Methods
    "156_ref_0006": "report_other",  # EU Regulation 1169/2011
    "156_ref_0009": "report_other",  # FAO Chemical and Technical Assessment
    "156_ref_0032": "report_other",  # European Commission Regulation
    "156_ref_0043": "report_other",  # IARC Monograph
    "156_ref_0044": "report_other",  # ISO 6227 International Standard
    "156_ref_0064": "report_other",  # TGK / Tarım ve Orman Bakanlığı
    "156_ref_0065": "report_other",  # TGK / Tarım ve Orman Bakanlığı
    "156_ref_0066": "report_other",  # TGK Kılavuz
    "156_ref_0069": "report_other",  # U.S. FDA Food Labeling Guide
    "156_ref_0075": "report_other",  # WHO news / assessment release
    "161_ref_0046": "report_other",  # Türkiye İstatistik Kurumu (TÜİK)
}

_PREPRINT_RE = re.compile(
    r"\b(arxiv|biorxiv|medrxiv|ssrn|preprint|techrxiv|chemrxiv|osf\s+preprints)\b",
    re.IGNORECASE,
)
_CONFERENCE_RE = re.compile(
    r"\b(proceedings|proc\.|conference|conf\.|symposium|symp\.|workshop|congress|"
    r"kongre|sempozyum|bildiri|cvpr|iccv|eccv|icml|iclr|neurips|nips|aaai|ijcai|"
    r"miccai|icassp|acmmm|siggraph|sigmod|kdd|acl|emnlp|naacl|coling|interspeech|"
    r"iros|icra|wacv|bmvc|icip|icpr|icme|isbi|igarss|embc|globecom|infocom|"
    r"mobicom|ubicomp|lncs|lecture notes in computer science)\b",
    re.IGNORECASE,
)
_THESIS_RE = re.compile(
    r"(yüksek lisans|doktora|dissertation|master'?s?\s+thesis|ph\.?d\.?\s+thesis|doctoral\s+thesis|\btez[iı]?\b)",
    re.IGNORECASE,
)
_PATENT_RE = re.compile(r"\b(patent|pat\.\s*no)\b", re.IGNORECASE)


def classify_kaynaklar_record(rec: dict) -> str:
    rid = rec.get("id", "")
    if rid in AUDITED_OVERRIDES:
        return AUDITED_OVERRIDES[rid]

    text = rec["text"]
    ents = {e["label"]: text[e["start"] : e["end"]] for e in rec.get("entities", [])}
    journal = ents.get("JOURNAL", "")

    if _PATENT_RE.search(text):
        return "patent"
    if _THESIS_RE.search(text):
        return "thesis"
    if _CONFERENCE_RE.search(journal) or _CONFERENCE_RE.search(text):
        return "conference"
    if _PREPRINT_RE.search(text):
        return "preprint"
    if "ISBN" in ents or "isbn" in text.lower():
        return "book"
    return "journal_article"


def verify_output(path: Path) -> int:
    if not path.exists():
        print(f"error: {path} does not exist", file=sys.stderr)
        return 1
    errors: list[str] = []
    counts: Counter[str] = Counter()
    pdfs: set[str] = set()
    total = 0
    with path.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            errs = validate_record(rec, line_no)
            errors.extend(errs)
            counts[rec["label"]] += 1
            pdfs.add(rec.get("source_pdf", ""))
            total += 1
    if errors:
        for e in errors[:20]:
            print(f"  ! {e}", file=sys.stderr)
        return 1
    print(f"Verified {total} records across {len(pdfs)} PDFs in {path}:")
    for lbl in LABELS:
        print(f"  {lbl:16s}: {counts[lbl]}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    if args.verify:
        return verify_output(args.output)

    if not args.input.exists():
        print(f"error: {args.input} not found", file=sys.stderr)
        return 2

    args.output.parent.mkdir(parents=True, exist_ok=True)
    counts: Counter[str] = Counter()
    written = 0
    with args.input.open("r", encoding="utf-8") as fin, args.output.open("w", encoding="utf-8") as fout:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            label = classify_kaynaklar_record(rec)
            out = {
                "id": rec.get("id", ""),
                "source_pdf": rec.get("source_pdf", ""),
                "source": "kaynaklar",
                "text": clean_citation_text(rec["text"], already_stripped=True),
                "label": label,
            }
            errs = validate_record(out)
            if errs:
                raise RuntimeError(f"Invalid record {out['id']}: {errs}")
            fout.write(json.dumps(out, ensure_ascii=False) + "\n")
            counts[label] += 1
            written += 1

    print(f"Wrote {written} labeled records to {args.output}")
    return verify_output(args.output)


if __name__ == "__main__":
    sys.exit(main())
