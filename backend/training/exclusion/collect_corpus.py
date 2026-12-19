"""Collect, format, and split a bilingual (EN + TR) citation reference-type corpus.

Combines:
  1. Crossref REST API (CC0 metadata) stratified across scholarly publication types.
  2. OpenAlex API (CC0 metadata) for Turkish-language works + international venues.
  3. Audited real PDF citations (`data/kaynaklar_types.jsonl`), strictly split by `source_pdf`.
  4. Curated templates for patents, Turkish/international institutional reports,
     standards, software, websites, Turkish theses, and hard journal-article negatives —
     with a strictly disjoint set of UNSEEN institutions/software/standards reserved
     solely for `unseen_test` to measure true zero-shot generalization.

Output under `backend/training/exclusion/data/dataset/`:
  - train.jsonl
  - validation.jsonl
  - test.jsonl                (combined stratified test split)
  - kaynaklar_test.jsonl      (held-out real PDF references, zero PDF overlap)
  - unseen_inst_test.jsonl    (unseen Turkish & international institutions/standards/software)
  - hard_negatives_test.jsonl (journal articles whose titles contain exclusion keywords)
  - corpus_stats.json

Usage:
    python -m backend.training.exclusion.collect_corpus
    python -m backend.training.exclusion.collect_corpus --verify
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import requests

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

DEFAULT_KAYNAKLAR = Path("backend/training/exclusion/data/kaynaklar_types.jsonl")
DEFAULT_CACHE_DIR = Path("backend/training/exclusion/data/collected")
DEFAULT_OUT_DIR = Path("backend/training/exclusion/data/dataset")

SEED = 20261210
USER_AGENT = "AtfiMemnuTrainingCollector/1.0 (https://github.com/temasictfic/ATF-I-MEMNU-NEV; mailto:research@atfi-memnu.local)"

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def _strip_html(s: str | None) -> str:
    if not s:
        return ""
    return _SPACE_RE.sub(" ", _HTML_TAG_RE.sub(" ", s)).strip()


def _dedup_key(text: str) -> str:
    return hashlib.sha1(text.lower().encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Multi-style citation renderer (APA, IEEE, Vancouver, Chicago, Harvard, TR)
# ---------------------------------------------------------------------------


def _fmt_authors(authors: list[tuple[str, str]], style: str, rng: random.Random) -> str:
    """Format list of (family, given) tuples into realistic style-specific author strings."""
    if not authors:
        return ""
    max_n = rng.choice([3, 4, 5, 6])
    truncated = len(authors) > max_n
    shown = authors[:max_n]

    def initials(given: str, dots: bool = True) -> str:
        parts = [p for p in re.split(r"[\s\-]+", given.strip()) if p]
        if not parts:
            return ""
        if dots:
            return " ".join(f"{p[0].upper()}." for p in parts[:2])
        return "".join(p[0].upper() for p in parts[:2])

    if style == "vancouver":
        formatted = [f"{fam} {initials(giv, dots=False)}".strip() for fam, giv in shown]
        out = ", ".join(formatted)
        if truncated:
            out += ", et al"
        return out

    if style == "ieee":
        formatted = [f"{initials(giv, dots=True)} {fam}".strip() for fam, giv in shown]
        if truncated:
            return f"{formatted[0]} et al."
        if len(formatted) == 1:
            return formatted[0]
        if len(formatted) == 2:
            return f"{formatted[0]} and {formatted[1]}"
        return ", ".join(formatted[:-1]) + f", and {formatted[-1]}"

    if style == "tr_informal":
        formatted = [
            f"{fam}, {initials(giv, dots=True)}".rstrip(", ") if giv else fam
            for fam, giv in shown
        ]
        if truncated:
            return ", ".join(formatted) + rng.choice([" ve ark.", ", vd.", " ve diğerleri"])
        if len(formatted) == 1:
            return formatted[0]
        return ", ".join(formatted[:-1]) + f" ve {formatted[-1]}"

    # APA / Harvard / Chicago
    formatted = [
        f"{fam}, {initials(giv, dots=True)}".rstrip(", ") if giv else fam
        for fam, giv in shown
    ]
    conj = rng.choice([" & ", ", & ", " and ", " ve "])
    if truncated:
        return ", ".join(formatted) + rng.choice([", et al.", ", vd."])
    if len(formatted) == 1:
        return formatted[0]
    return ", ".join(formatted[:-1]) + conj + formatted[-1]


def _maybe_doi(doi: str, style: str, rng: random.Random) -> str:
    if not doi or rng.random() < 0.35:
        return ""
    doi = doi.removeprefix("https://doi.org/").removeprefix("http://doi.org/").strip()
    if style == "ieee":
        return f", doi: {doi}."
    fmt = rng.choice(
        [
            f" https://doi.org/{doi}",
            f" DOI: {doi}",
            f" doi:{doi}",
        ]
    )
    return fmt


def render_citation(meta: dict[str, Any], rng: random.Random) -> str | None:
    """Render a structured bibliographic dict into a realistic citation string."""
    title = _strip_html(meta.get("title"))
    if not title or len(title) < 8:
        return None
    label = meta["label"]
    authors: list[tuple[str, str]] = meta.get("authors") or []
    year = meta.get("year") or rng.randint(2002, 2025)
    venue = _strip_html(meta.get("venue"))
    publisher = _strip_html(meta.get("publisher"))
    volume = _strip_html(meta.get("volume"))
    issue = _strip_html(meta.get("issue"))
    pages = _strip_html(meta.get("pages"))
    doi = _strip_html(meta.get("doi"))
    isbn = _strip_html(meta.get("isbn"))
    url = _strip_html(meta.get("url"))
    is_tr = bool(meta.get("is_tr"))

    if is_tr:
        style = rng.choices(
            ["apa", "tr_informal", "harvard", "vancouver", "ieee"],
            weights=[0.35, 0.35, 0.12, 0.10, 0.08],
        )[0]
    else:
        style = rng.choices(
            ["apa", "ieee", "vancouver", "chicago", "tr_informal"],
            weights=[0.34, 0.24, 0.18, 0.14, 0.10],
        )[0]

    auth_str = _fmt_authors(authors, style, rng)
    doi_str = _maybe_doi(doi, style, rng)

    # Label-specific rendering so every type looks like real PDF bibliographies
    if label == "journal_article":
        if not venue:
            return None
        # Occasionally append an arXiv DOI to a real journal article (seen in real PDFs!)
        if not doi_str and rng.random() < 0.03:
            doi_str = f" https://doi.org/10.48550/arXiv.{rng.randint(17,25)}{rng.randint(1,12):02d}.{rng.randint(10000,99999)}"
        if style == "ieee":
            vol_s = f", vol. {volume}" if volume else ""
            iss_s = f", no. {issue}" if issue else ""
            pg_s = f", pp. {pages}" if pages else ""
            return f'{auth_str}, "{title}," {venue}{vol_s}{iss_s}{pg_s}, {year}{doi_str or "."}'
        if style == "vancouver":
            vi = f"{volume}({issue})" if volume and issue else volume
            pg = f":{pages}" if pages else ""
            tail = f"{year};{vi}{pg}." if vi else f"{year}."
            return f"{auth_str}. {title}. {venue}. {tail}{doi_str}"
        if style == "tr_informal":
            vi = f"{volume} ({issue})" if volume and issue else volume
            parts = [p for p in [venue, vi, pages] if p]
            return f'{auth_str} {year}. "{title}", {", ".join(parts)}.{doi_str}'
        if style == "chicago":
            vi = f"{volume}, no. {issue}" if volume and issue else volume
            pg = f": {pages}" if pages else ""
            return f'{auth_str}. {year}. "{title}." {venue} {vi}{pg}.{doi_str}'
        # APA
        vi = f"{volume}({issue})" if volume and issue else volume
        parts = [p for p in [venue, vi, pages] if p]
        return f"{auth_str} ({year}). {title}. {', '.join(parts)}.{doi_str}"

    if label == "conference":
        conf_venue = venue or publisher
        if not conf_venue:
            return None
        in_kw = rng.choice(["In ", "In: ", "İçinde: ", ""]) if is_tr else rng.choice(["In ", "In: ", "in ", ""])
        pg_s = f" (pp. {pages})" if pages else ""
        pub_s = f", {publisher}" if publisher and publisher.lower() not in conf_venue.lower() else ""
        if style == "ieee":
            pg_i = f", pp. {pages}" if pages else ""
            return f'{auth_str}, "{title}," {in_kw}{conf_venue}{pg_i}, {year}{pub_s}{doi_str or "."}'
        if style == "tr_informal":
            pg_t = f", ss. {pages}" if pages else ""
            return f'{auth_str} {year}. "{title}", {in_kw}{conf_venue}{pg_t}{pub_s}.{doi_str}'
        return f"{auth_str} ({year}). {title}. {in_kw}{conf_venue}{pg_s}{pub_s}.{doi_str}"

    if label == "book":
        pub = publisher or venue or "Springer"
        # Deliberately omit ISBN on ~75% of books so the model learns book structure without needing "ISBN"!
        isbn_s = f" ISBN: {isbn}." if (isbn and rng.random() < 0.25) else ""
        ed_s = rng.choice(["", "", "", " (2nd ed.)", " (3rd ed.)", ", 2. Baskı"]) if not is_tr else rng.choice(["", "", " (2. Baskı)", ", 3. Basım"])
        city = rng.choice(["", "New York: ", "London: ", "Cham: ", "Berlin: ", "Ankara: ", "İstanbul: "]) if rng.random() < 0.45 else ""
        if style == "ieee":
            return f"{auth_str}, {title}{ed_s}. {city}{pub}, {year}.{isbn_s}{doi_str}"
        if style == "tr_informal":
            return f'{auth_str} {year}. "{title}"{ed_s}. {city}{pub}.{isbn_s}{doi_str}'
        return f"{auth_str} ({year}). {title}{ed_s}. {city}{pub}.{isbn_s}{doi_str}"

    if label == "book_chapter":
        book_title = venue or "Handbook of Applied Research"
        pub = publisher or "Springer"
        ed_name = rng.choice(["A. Smith & B. Jones", "M. Yılmaz", "R. K. Sharma", "H. Demir & S. Kaya", "J. Miller"])
        pg_s = f" (pp. {pages})" if pages else (f" (ss. {rng.randint(15,120)}-{rng.randint(130,240)})" if is_tr else f" (pp. {rng.randint(15,120)}-{rng.randint(130,240)})")
        if is_tr and rng.random() < 0.55:
            return f"{auth_str} ({year}). {title}. {ed_name} (Ed.), {book_title} içinde{pg_s}. {pub}.{doi_str}"
        if style == "ieee":
            ch_no = f"ch. {rng.randint(1, 18)}, " if rng.random() < 0.4 else ""
            return f'{auth_str}, "{title}," {ch_no}in {book_title}, {ed_name}, Eds. {pub}, {year}, pp. {pages or "45-72"}.{doi_str}'
        return f"{auth_str} ({year}). {title}. In {ed_name} (Eds.), {book_title}{pg_s}. {pub}.{doi_str}"

    if label == "thesis":
        uni = publisher or venue or ("İstanbul Teknik Üniversitesi" if is_tr else "Massachusetts Institute of Technology")
        if is_tr:
            deg = rng.choice(
                [
                    "Yüksek Lisans Tezi",
                    "Doktora Tezi",
                    "Yüksek lisans tezi",
                    "Doktora tezi",
                    "Tıpta Uzmanlık Tezi",
                    "Yayınlanmamış Yüksek Lisans Tezi",
                    "Yayımlanmamış Doktora Tezi",
                ]
            )
            inst = rng.choice(["Fen Bilimleri Enstitüsü", "Sosyal Bilimler Enstitüsü", "Sağlık Bilimleri Enstitüsü", "Lisansüstü Eğitim Enstitüsü"])
            return f"{auth_str} ({year}). {title} [{deg}]. {uni}, {inst}."
        deg = rng.choice(
            [
                "PhD Thesis",
                "Ph.D. Dissertation",
                "Doctoral dissertation",
                "Master's thesis",
                "Master Thesis",
                "Doctoral thesis",
            ]
        )
        if rng.random() < 0.5:
            return f"{auth_str} ({year}). {title} [{deg}, {uni}].{doi_str}"
        return f'{auth_str}, "{title}," {deg}, {uni}, {year}.{doi_str}'

    if label == "preprint":
        server = venue or publisher or "arXiv"
        if "arxiv" in server.lower() or "arxiv" in doi.lower():
            aid = f"{rng.randint(18,25)}{rng.randint(1,12):02d}.{rng.randint(10000,99999)}"
            v_str = rng.choice([f"arXiv preprint arXiv:{aid}", f"arXiv:{aid}", "arXiv"])
            link = f" https://doi.org/10.48550/arXiv.{aid}" if rng.random() < 0.5 else f" https://arxiv.org/abs/{aid}"
            return f"{auth_str} ({year}). {title}. {v_str}.{link}"
        if "ssrn" in server.lower() or "ssrn" in doi.lower():
            return f"{auth_str} ({year}). {title}. Available at SSRN {rng.randint(3000000, 4999999)}.{doi_str}"
        tag = rng.choice([server, f"{server} preprint", f"Preprint at {server}"])
        return f"{auth_str} ({year}). {title}. {tag}.{doi_str}"

    if label == "report_other":
        org = publisher or venue or auth_str or "Technical Report"
        if not auth_str:
            auth_str = org
        rep_no = f" (Report No. {rng.randint(10,999)}/{year})" if rng.random() < 0.3 else ""
        url_s = f" {url}" if url and rng.random() < 0.5 else doi_str
        return f"{auth_str} ({year}). {title}{rep_no}. {org}.{url_s}"

    return None


# ---------------------------------------------------------------------------
# Crossref & OpenAlex fetchers (CC0 metadata, cached on disk)
# ---------------------------------------------------------------------------


def _parse_crossref_item(item: dict[str, Any], label: str) -> dict[str, Any]:
    title_list = item.get("title") or []
    title = title_list[0] if title_list else ""
    authors = []
    for a in (item.get("author") or [])[:8]:
        fam = (a.get("family") or a.get("name") or "").strip()
        giv = (a.get("given") or "").strip()
        if fam:
            authors.append((fam, giv))
    year = None
    for key in ("published-print", "published-online", "issued", "created"):
        dp = (item.get(key) or {}).get("date-parts")
        if dp and dp[0] and dp[0][0]:
            year = int(dp[0][0])
            break
    container = (item.get("container-title") or [""])[0]
    event = (item.get("event") or {}).get("name", "")
    venue = container or event
    isbns = item.get("ISBN") or []
    return {
        "label": label,
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        "publisher": item.get("publisher") or "",
        "volume": str(item.get("volume") or ""),
        "issue": str(item.get("issue") or ""),
        "pages": str(item.get("page") or ""),
        "doi": item.get("DOI") or "",
        "isbn": isbns[0] if isbns else "",
        "url": item.get("URL") or "",
        "is_tr": False,
        "source": "crossref",
    }


def fetch_crossref(session: requests.Session, cache_dir: Path, targets: dict[str, int]) -> list[dict[str, Any]]:
    cache_file = cache_dir / "crossref_raw.jsonl"
    if cache_file.exists():
        print(f"  [cache] loading {cache_file}")
        return [json.loads(l) for l in cache_file.open("r", encoding="utf-8") if l.strip()]

    cr_type_map: list[tuple[str, str, int]] = [
        ("journal-article", "journal_article", targets.get("journal_article", 1400)),
        ("proceedings-article", "conference", targets.get("conference", 1100)),
        ("book", "book", targets.get("book", 900)),
        ("book-chapter", "book_chapter", targets.get("book_chapter", 900)),
        ("dissertation", "thesis", targets.get("thesis", 700)),
        ("posted-content", "preprint", targets.get("preprint", 800)),
        ("report", "report_other", targets.get("report", 600)),
        ("standard", "report_other", targets.get("standard", 250)),
        ("dataset", "report_other", targets.get("dataset", 200)),
    ]

    all_records: list[dict[str, Any]] = []
    for cr_type, label, count in cr_type_map:
        collected = 0
        cursor = "*"
        retries = 0
        print(f"  [crossref] fetching {count} x {cr_type} -> {label}...")
        while collected < count and retries < 5:
            rows = min(200, count - collected)
            params = {
                "filter": f"type:{cr_type},from-pub-date:2001-01-01",
                "rows": rows,
                "cursor": cursor,
                "select": "DOI,title,author,container-title,publisher,issued,published-print,volume,issue,page,ISBN,URL,event",
            }
            try:
                resp = session.get("https://api.crossref.org/works", params=params, timeout=30)
                if resp.status_code != 200:
                    retries += 1
                    time.sleep(1.5 * retries)
                    continue
                msg = resp.json().get("message") or {}
                items = msg.get("items") or []
                if not items:
                    break
                next_cursor = msg.get("next-cursor")
                for it in items:
                    parsed = _parse_crossref_item(it, label)
                    if parsed["title"] and (parsed["authors"] or label == "report_other"):
                        all_records.append(parsed)
                        collected += 1
                        if collected >= count:
                            break
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
                retries = 0
                time.sleep(0.15)
            except Exception as exc:  # noqa: BLE001
                retries += 1
                print(f"    warn: crossref {cr_type} retry {retries}: {exc}")
                time.sleep(2.0 * retries)
        print(f"    got {collected}")

    cache_dir.mkdir(parents=True, exist_ok=True)
    with cache_file.open("w", encoding="utf-8") as f:
        for r in all_records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return all_records


def _parse_openalex_item(item: dict[str, Any], label: str, is_tr: bool) -> dict[str, Any]:
    title = item.get("title") or ""
    authors = []
    for auth in (item.get("authorships") or [])[:8]:
        name = ((auth.get("author") or {}).get("display_name") or "").strip()
        if not name:
            continue
        parts = name.split()
        if len(parts) >= 2:
            authors.append((parts[-1], " ".join(parts[:-1])))
        else:
            authors.append((name, ""))
    loc = item.get("primary_location") or {}
    src = loc.get("source") or {}
    venue = src.get("display_name") or ""
    publisher = src.get("host_organization_name") or ""
    bib = item.get("biblio") or {}
    fp = bib.get("first_page") or ""
    lp = bib.get("last_page") or ""
    pages = f"{fp}-{lp}" if fp and lp and fp != lp else fp
    return {
        "label": label,
        "title": title,
        "authors": authors,
        "year": item.get("publication_year"),
        "venue": venue,
        "publisher": publisher,
        "volume": str(bib.get("volume") or ""),
        "issue": str(bib.get("issue") or ""),
        "pages": pages,
        "doi": item.get("doi") or "",
        "isbn": "",
        "url": loc.get("landing_page_url") or "",
        "is_tr": is_tr,
        "source": "openalex_tr" if is_tr else "openalex",
    }


def fetch_openalex(session: requests.Session, cache_dir: Path) -> list[dict[str, Any]]:
    cache_file = cache_dir / "openalex_raw.jsonl"
    if cache_file.exists():
        print(f"  [cache] loading {cache_file}")
        return [json.loads(l) for l in cache_file.open("r", encoding="utf-8") if l.strip()]

    queries: list[tuple[str, str, bool, int]] = [
        # Turkish scholarly corpus
        ("language:tr,type:article,primary_location.source.type:journal,publication_year:>2000", "journal_article", True, 1100),
        ("language:tr,type:book,publication_year:>2000", "book", True, 350),
        ("language:tr,type:book-chapter,publication_year:>2000", "book_chapter", True, 350),
        ("language:tr,type:dissertation,publication_year:>2000", "thesis", True, 400),
        ("language:en,type:dissertation,publication_year:>2005", "thesis", False, 400),
        ("language:tr,type:report,publication_year:>2000", "report_other", True, 250),
        # International conferences & preprints from OpenAlex for extra venue diversity
        ("type:article,primary_location.source.type:conference,publication_year:>2005", "conference", False, 500),
        ("type:preprint,publication_year:>2015", "preprint", False, 350),
    ]

    all_records: list[dict[str, Any]] = []
    for flt, label, is_tr, count in queries:
        collected = 0
        cursor = "*"
        retries = 0
        print(f"  [openalex] fetching {count} x ({flt[:45]}...) -> {label}...")
        while collected < count and retries < 4:
            per_page = min(200, count - collected)
            params = {
                "filter": flt,
                "per-page": per_page,
                "cursor": cursor,
                "select": "title,authorships,publication_year,primary_location,biblio,doi",
            }
            try:
                resp = session.get("https://api.openalex.org/works", params=params, timeout=30)
                if resp.status_code != 200:
                    retries += 1
                    time.sleep(1.5 * retries)
                    continue
                data = resp.json()
                results = data.get("results") or []
                if not results:
                    break
                next_cursor = (data.get("meta") or {}).get("next_cursor")
                for it in results:
                    parsed = _parse_openalex_item(it, label, is_tr)
                    if parsed["title"] and (parsed["authors"] or label == "report_other"):
                        all_records.append(parsed)
                        collected += 1
                        if collected >= count:
                            break
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
                retries = 0
                time.sleep(0.12)
            except Exception as exc:  # noqa: BLE001
                retries += 1
                print(f"    warn: openalex retry {retries}: {exc}")
                time.sleep(2.0 * retries)
        print(f"    got {collected}")

    cache_dir.mkdir(parents=True, exist_ok=True)
    with cache_file.open("w", encoding="utf-8") as f:
        for r in all_records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return all_records


# ---------------------------------------------------------------------------
# Curated synthetic / template generators (strictly disjoint train vs test!)
# ---------------------------------------------------------------------------

_TR_NAMES = [
    ("Yılmaz", "A."), ("Kaya", "M."), ("Demir", "S."), ("Çelik", "E."), ("Şahin", "H."),
    ("Yıldız", "Ö."), ("Öztürk", "B."), ("Aydın", "G."), ("Özdemir", "F."), ("Arslan", "T."),
    ("Doğan", "C."), ("Kılıç", "N."), ("Aslan", "R."), ("Çetin", "D."), ("Kara", "K."),
    ("Koç", "İ."), ("Kurt", "U."), ("Özkan", "P."), ("Şimşek", "Z."), ("Polat", "Y."),
]
_EN_NAMES = [
    ("Smith", "J."), ("Johnson", "R."), ("Williams", "L."), ("Brown", "M."), ("Jones", "K."),
    ("Garcia", "C."), ("Miller", "D."), ("Davis", "P."), ("Wilson", "T."), ("Anderson", "S."),
    ("Taylor", "E."), ("Thomas", "A."), ("Moore", "H."), ("Martin", "B."), ("Lee", "W."),
    ("Wang", "X."), ("Zhang", "Y."), ("Chen", "H."), ("Patel", "N."), ("Müller", "F."),
]

# Institutions strictly split: TRAIN/VAL vs UNSEEN_TEST (zero overlap!)
_TRAIN_TR_INSTITUTIONS = [
    ("TÜİK", "Türkiye İstatistik Kurumu", "https://data.tuik.gov.tr/"),
    ("KGM", "Karayolları Genel Müdürlüğü", "https://www.kgm.gov.tr/"),
    ("T.C. Sağlık Bakanlığı", "Türkiye Cumhuriyeti Sağlık Bakanlığı", "https://www.saglik.gov.tr/"),
    ("T.C. Milli Eğitim Bakanlığı", "T.C. Millî Eğitim Bakanlığı", "https://www.meb.gov.tr/"),
    ("SSB", "Savunma Sanayii Başkanlığı", "https://www.ssb.gov.tr/"),
    ("SBB", "T.C. Cumhurbaşkanlığı Strateji ve Bütçe Başkanlığı", "https://www.sbb.gov.tr/"),
    ("T.C. Tarım ve Orman Bakanlığı", "Tarım ve Orman Bakanlığı", "https://www.tarimorman.gov.tr/"),
    ("T.C. Ticaret Bakanlığı", "Ticaret Bakanlığı", "https://www.ticaret.gov.tr/"),
    ("T.C. Sanayi ve Teknoloji Bakanlığı", "Sanayi ve Teknoloji Bakanlığı", "https://www.sanayi.gov.tr/"),
    ("T.C. Enerji ve Tabii Kaynaklar Bakanlığı", "Enerji ve Tabii Kaynaklar Bakanlığı", "https://enerji.gov.tr/"),
    ("T.C. İçişleri Bakanlığı", "İçişleri Bakanlığı", "https://www.icisleri.gov.tr/"),
    ("T.C. Adalet Bakanlığı", "Adalet Bakanlığı", "https://www.adalet.gov.tr/"),
    ("TİTCK", "Türkiye İlaç ve Tıbbi Cihaz Kurumu", "https://www.titck.gov.tr/"),
    ("KVKK", "Kişisel Verileri Koruma Kurumu", "https://www.kvkk.gov.tr/"),
    ("DPT", "Devlet Planlama Teşkilatı", "https://www.sbb.gov.tr/"),
]

_TRAIN_INTL_INSTITUTIONS = [
    ("OECD", "Organisation for Economic Co-operation and Development", "https://www.oecd.org/"),
    ("EC", "European Commission", "https://ec.europa.eu/"),
    ("NIST", "National Institute of Standards and Technology", "https://www.nist.gov/"),
    ("WEF", "World Economic Forum", "https://www.weforum.org/"),
    ("EFSA", "European Food Safety Authority", "https://www.efsa.europa.eu/"),
    ("FAO", "Food and Agriculture Organization of the United Nations", "https://www.fao.org/"),
    ("EASA", "European Union Aviation Safety Agency", "https://www.easa.europa.eu/"),
    ("IATA", "International Air Transport Association", "https://www.iata.org/"),
    ("ICAO", "International Civil Aviation Organization", "https://www.icao.int/"),
    ("WHO", "World Health Organization", "https://www.who.int/"),
    ("FDA", "U.S. Food and Drug Administration", "https://www.fda.gov/"),
    ("IARC", "International Agency for Research on Cancer", "https://www.iarc.who.int/"),
    ("IEA", "International Energy Agency", "https://www.iea.org/"),
    ("IPCC", "Intergovernmental Panel on Climate Change", "https://www.ipcc.ch/"),
    ("ITU", "International Telecommunication Union", "https://www.itu.int/"),
    ("AOAC", "Association of Official Analytical Chemists", "https://www.aoac.org/"),
]

_TRAIN_SOFTWARE_STANDARDS = [
    ("Dassault Systèmes", "CST Studio Suite Electromagnetic Simulation Software", "https://www.3ds.com/"),
    ("MathWorks", "MATLAB and Simulink User's Guide", "https://www.mathworks.com/"),
    ("ANSYS Inc.", "ANSYS Fluent Theory Guide, Release 2023 R1", "https://www.ansys.com/"),
    ("R Core Team", "R: A Language and Environment for Statistical Computing. R Foundation for Statistical Computing, Vienna, Austria", "https://www.R-project.org/"),
    ("CVAT.ai Corporation", "Computer Vision Annotation Tool (CVAT)", "https://www.cvat.ai/"),
    ("ISO", "ISO/IEC 27001 Information Security Management Systems — Requirements", ""),
    ("ISO", "ISO 9001 Quality Management Systems — Requirements", ""),
    ("IEC", "IEC 61508 Functional Safety of Electrical/Electronic/Programmable Electronic Safety-Related Systems", ""),
    ("IEEE", "IEEE Std 802.11-2020: IEEE Standard for Information Technology — Telecommunications and Information Exchange Between Systems", ""),
    ("IEEE", "IEEE Std 754-2019: IEEE Standard for Floating-Point Arithmetic", ""),
    ("OpenAI", "GPT-4 Technical Report", "https://openai.com/research/gpt-4"),
    ("Python Software Foundation", "Python Language Reference, version 3.12", "https://docs.python.org/3/"),
    ("Hugging Face", "Transformers Documentation", "https://huggingface.co/docs/transformers"),
]

# STRICTLY HELD-OUT UNSEEN INSTITUTIONS / STANDARDS / SOFTWARE (NEVER IN TRAIN/VAL!)
_UNSEEN_TR_INSTITUTIONS = [
    ("AFAD", "Afet ve Acil Durum Yönetimi Başkanlığı", "https://www.afad.gov.tr/"),
    ("TÜBİTAK", "Türkiye Bilimsel ve Teknolojik Araştırma Kurumu", "https://www.tubitak.gov.tr/"),
    ("TCMB", "Türkiye Cumhuriyet Merkez Bankası", "https://www.tcmb.gov.tr/"),
    ("T.C. Ulaştırma ve Altyapı Bakanlığı", "Ulaştırma ve Altyapı Bakanlığı", "https://www.uab.gov.tr/"),
    ("T.C. Çevre, Şehircilik ve İklim Değişikliği Bakanlığı", "Çevre, Şehircilik ve İklim Değişikliği Bakanlığı", "https://csb.gov.tr/"),
    ("T.C. Hazine ve Maliye Bakanlığı", "Hazine ve Maliye Bakanlığı", "https://www.hmb.gov.tr/"),
    ("BDDK", "Bankacılık Düzenleme ve Denetleme Kurumu", "https://www.bddk.org.tr/"),
    ("EPDK", "Enerji Piyasası Düzenleme Kurumu", "https://www.epdk.gov.tr/"),
    ("BTK", "Bilgi Teknolojileri ve İletişim Kurumu", "https://www.btk.gov.tr/"),
    ("YÖK", "Yükseköğretim Kurulu", "https://www.yok.gov.tr/"),
    ("TSE", "Türk Standardları Enstitüsü", "https://www.tse.org.tr/"),
    ("DSİ", "Devlet Su İşleri Genel Müdürlüğü", "https://www.dsi.gov.tr/"),
    ("SGK", "Sosyal Güvenlik Kurumu", "https://www.sgk.gov.tr/"),
    ("MTA", "Maden Tetkik ve Arama Genel Müdürlüğü", "https://www.mta.gov.tr/"),
]

_UNSEEN_INTL_INSTITUTIONS = [
    ("UNESCO", "United Nations Educational, Scientific and Cultural Organization", "https://www.unesco.org/"),
    ("UNICEF", "United Nations Children's Fund", "https://www.unicef.org/"),
    ("World Bank", "The World Bank Group", "https://www.worldbank.org/"),
    ("IMF", "International Monetary Fund", "https://www.imf.org/"),
    ("ILO", "International Labour Organization", "https://www.ilo.org/"),
    ("WTO", "World Trade Organization", "https://www.wto.org/"),
    ("NASA", "National Aeronautics and Space Administration", "https://www.nasa.gov/"),
    ("ESA", "European Space Agency", "https://www.esa.int/"),
    ("CDC", "Centers for Disease Control and Prevention", "https://www.cdc.gov/"),
    ("EMA", "European Medicines Agency", "https://www.ema.europa.eu/"),
    ("EPA", "U.S. Environmental Protection Agency", "https://www.epa.gov/"),
    ("EEA", "European Environment Agency", "https://www.eea.europa.eu/"),
]

_UNSEEN_SOFTWARE_STANDARDS = [
    ("COMSOL AB", "COMSOL Multiphysics Reference Manual, Version 6.2", "https://www.comsol.com/"),
    ("IBM Corp.", "IBM SPSS Statistics for Windows, Version 29.0. Armonk, NY", "https://www.ibm.com/spss"),
    ("QGIS Development Team", "QGIS Geographic Information System. Open Source Geospatial Foundation", "https://qgis.org/"),
    ("Autodesk Inc.", "AutoCAD 2024 User Documentation", "https://www.autodesk.com/"),
    ("ASTM International", "ASTM E8/E8M-22 Standard Test Methods for Tension Testing of Metallic Materials, West Conshohocken, PA", ""),
    ("ANSI", "ANSI/ASHRAE Standard 55-2020: Thermal Environmental Conditions for Human Occupancy", ""),
    ("DIN", "DIN EN 1992-1-1 Eurocode 2: Design of Concrete Structures", ""),
    ("CEN", "EN 50126 Railway Applications — The Specification and Demonstration of Reliability, Availability, Maintainability and Safety", ""),
]

_TR_REPORT_TOPICS = [
    "2023 Yılı Faaliyet Raporu",
    "Ulusal Strateji ve Eylem Planı",
    "Türkiye Sağlık İstatistikleri Yıllığı",
    "Sektörel Değerlendirme ve İstatistik Raporu",
    "Teknik Kılavuz ve Uygulama Yönetmeliği",
    "Dijital Dönüşüm ve Yapay Zeka Yol Haritası",
    "Enerji Verimliliği ve İklim Değişikliği Raporu",
    "Bölgesel Kalkınma ve Altyapı Envanteri",
    "Yıllık Ekonomik Görünüm ve Politika Notu",
    "Gıda Güvenliği ve Denetim Kılavuzu",
    "Resmi İstatistik Programı Bülteni",
    "Sürdürülebilir Ulaşım ve Lojistik Master Planı",
]

_EN_REPORT_TOPICS = [
    "Annual Statistical Outlook and Policy Brief",
    "Global Assessment Report on Risk Management",
    "Technical Guidelines for Regulatory Compliance",
    "World Economic and Social Survey",
    "Safety Standards and Operational Manual",
    "Digital Infrastructure and Innovation Review",
    "Environmental Monitoring and Impact Assessment",
    "Strategic Framework and Implementation Roadmap",
    "Official Technical Specification and Data Handbook",
    "Public Health Surveillance and Epidemiological Bulletin",
    "Working Paper on Trade and Industrial Competitiveness",
    "Guidance Document on Quality Assurance Procedures",
]


def generate_institutions_and_reports(
    tr_insts: list[tuple[str, str, str]],
    intl_insts: list[tuple[str, str, str]],
    sw_stds: list[tuple[str, str, str]],
    n_total: int,
    rng: random.Random,
    source_tag: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cities_tr = ["Ankara", "İstanbul", "Ankara, Türkiye"]
    cities_en = ["Geneva", "Paris", "Brussels", "Washington, DC", "London", "Rome", "Vienna", "New York"]

    for i in range(n_total):
        kind = i % 3
        year = rng.randint(2002, 2025)
        if kind == 0:
            abbr, full, url = rng.choice(tr_insts)
            topic = rng.choice(_TR_REPORT_TOPICS)
            city = rng.choice(cities_tr)
            org_label = rng.choice([abbr, full, f"{full} ({abbr})"])
            url_part = f" {url}" if rng.random() < 0.45 else ""
            tpl = rng.choice(
                [
                    f"{org_label} ({year}). {topic}. {city}.{url_part}",
                    f'{org_label}. {year}. "{topic}". {city}.{url_part}',
                    f"{org_label}, {topic}, {city}, {year}.{url_part}",
                    f"{org_label} ({year}). {topic} (Yayın No: {rng.randint(100, 9999)}). {city}.",
                ]
            )
        elif kind == 1:
            abbr, full, url = rng.choice(intl_insts)
            topic = rng.choice(_EN_REPORT_TOPICS)
            city = rng.choice(cities_en)
            org_label = rng.choice([abbr, full, f"{full} ({abbr})"])
            url_part = f" {url}" if rng.random() < 0.45 else ""
            tpl = rng.choice(
                [
                    f"{org_label} ({year}). {topic}. {city}: {full}.{url_part}",
                    f"{org_label}. {year}. {topic}. Technical Report, {city}.{url_part}",
                    f'{org_label}, "{topic}," {full}, {city}, {year}.{url_part}',
                    f"{org_label} ({year}). {topic} (Working Paper No. {rng.randint(10, 450)}). {city}.",
                ]
            )
        else:
            vendor, prod, url = rng.choice(sw_stds)
            url_part = f" [Online]. Available: {url}" if (url and rng.random() < 0.45) else ""
            tpl = rng.choice(
                [
                    f"{vendor} ({year}). {prod}.{url_part}",
                    f"{vendor}, {prod}, {year}.{url_part}",
                    f'{vendor}. {year}. "{prod}".{url_part}',
                ]
            )
        out.append({"text": clean_citation_text(tpl), "label": "report_other", "source": source_tag})
    return out


_PATENT_TITLES_EN = [
    "Method and apparatus for optical signal modulation",
    "System and method for automated anomaly detection in sensor networks",
    "Lithium-ion battery cathode composition and manufacturing process",
    "Adaptive beamforming antenna array for millimeter-wave communications",
    "Biodegradable polymer scaffold for controlled drug release",
    "Neural network accelerator hardware architecture with sparse matrix compression",
    "Autonomous vehicle lidar calibration and obstacle tracking apparatus",
    "Microfluidic diagnostic chip for rapid nucleic acid amplification",
    "High-efficiency photovoltaic cell with perovskite tandem layer",
    "Robotic surgical manipulator with haptic force feedback",
    "Ultrasonic non-destructive testing transducer assembly",
    "Cryptographic authentication protocol for embedded IoT devices",
]

_PATENT_TITLES_TR = [
    "Otonom araçlar için gerçek zamanlı engel algılama sistemi ve yöntemi",
    "Yüksek verimli hibrit güneş pili üretim yöntemi",
    "Mikroakışkan tabanlı hızlı biyomedikal tanı cihazı",
    "Kompozit malzeme için tahribatsız ultrasonik muayene düzeneği",
    "Akıllı şebekelerde yük dengeleme kontrol algoritması ve düzeneği",
    "Tıbbi görüntülemede yapay zeka destekli otomatik segmentasyon sistemi",
]


def generate_patents(n_total: int, rng: random.Random, source_tag: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for _ in range(n_total):
        year = rng.randint(2001, 2025)
        is_tr = rng.random() < 0.28
        if is_tr:
            names = rng.sample(_TR_NAMES, rng.randint(1, 3))
            auth = _fmt_authors(names, "apa", rng)
            title = rng.choice(_PATENT_TITLES_TR)
            pno = f"TR {year} {rng.randint(10000, 99999)} B"
            tpl = rng.choice(
                [
                    f"{auth} ({year}). {title}. Türk Patent ve Marka Kurumu, Patent No: {pno}.",
                    f"{auth} ({year}). {title}. Patent No. {pno}.",
                    f'{auth}, "{title}," Türk Patent {pno}, {year}.',
                    f"{auth} ({year}). {title} (TR Patent Başvuru No. {year}/{rng.randint(10000,99999)}). Ankara.",
                ]
            )
        else:
            names = rng.sample(_EN_NAMES, rng.randint(1, 3))
            auth = _fmt_authors(names, rng.choice(["apa", "ieee"]), rng)
            title = rng.choice(_PATENT_TITLES_EN)
            kind = rng.choice(["US", "EP", "WO"])
            if kind == "US":
                pno = f"U.S. Patent {rng.randint(7,12)},{rng.randint(100,999)},{rng.randint(100,999)}"
                pno2 = f"US{rng.randint(7000000, 11999999)}B2"
                tpl = rng.choice(
                    [
                        f"{auth} ({year}). {title} ({pno}). U.S. Patent and Trademark Office.",
                        f'{auth}, "{title}," {pno}, {rng.choice(["Jan.", "Mar.", "Jun.", "Oct."])} {rng.randint(1,28)}, {year}.',
                        f"{auth} ({year}). {title}. Patent Number {pno2}.",
                    ]
                )
            elif kind == "EP":
                pno = f"EP {rng.randint(1000000, 4200000)} B1"
                tpl = rng.choice(
                    [
                        f"{auth} ({year}). {title}. European Patent Office, Patent No. {pno}.",
                        f'{auth}, "{title}," European Patent {pno}, {year}.',
                    ]
                )
            else:
                pno = f"WO {year}/{rng.randint(100000, 999999)} A1"
                tpl = f"{auth} ({year}). {title}. World Intellectual Property Organization, Patent No. {pno}."
        out.append({"text": clean_citation_text(tpl), "label": "patent", "source": source_tag})
    return out


_TR_UNIVERSITIES_TRAIN = [
    "İstanbul Teknik Üniversitesi", "Orta Doğu Teknik Üniversitesi", "Hacettepe Üniversitesi",
    "Ankara Üniversitesi", "Ege Üniversitesi", "Boğaziçi Üniversitesi", "Gazi Üniversitesi",
    "Yıldız Teknik Üniversitesi", "İstanbul Üniversitesi", "Dokuz Eylül Üniversitesi",
    "Marmara Üniversitesi", "Karadeniz Teknik Üniversitesi", "Selçuk Üniversitesi",
]
_TR_UNIVERSITIES_TEST = [
    "Bilkent Üniversitesi", "Koç Üniversitesi", "Sabancı Üniversitesi",
    "Erciyes Üniversitesi", "Çukurova Üniversitesi", "Uludağ Üniversitesi", "Akdeniz Üniversitesi",
]
_TR_THESIS_TOPICS = [
    "Derin öğrenme tabanlı tıbbi görüntü segmentasyonu ve sınıflandırma yaklaşımları",
    "Yenilenebilir enerji entegrasyonlu akıllı şebekelerde optimizasyon modelleri",
    "Türkçe doğal dil işleme için dönüştürücü tabanlı dil modellerinin performans analizi",
    "Sürdürülebilir tedarik zinciri yönetiminde çok kriterli karar verme yöntemleri",
    "Deprem mühendisliğinde betonarme yapıların doğrusal olmayan dinamik analizi",
    "Mikroşerit yama anten tasarımı ve milimetre dalga uygulamaları",
    "Gıda güvenliğinde hızlı spektroskopik analiz tekniklerinin geliştirilmesi",
    "Otonom insansız hava araçları için görsel tabanlı navigasyon algoritmaları",
    "Hastane bilgi yönetim sistemlerinde veri madenciliği ile erken tanı tahmini",
    "Kentsel ulaşım ağlarında trafik akışı tahmini ve sinyalizasyon optimizasyonu",
]


def generate_turkish_theses(unis: list[str], n_total: int, rng: random.Random, source_tag: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    institutes = ["Fen Bilimleri Enstitüsü", "Sosyal Bilimler Enstitüsü", "Sağlık Bilimleri Enstitüsü", "Lisansüstü Eğitim Enstitüsü"]
    degrees = [
        "Yüksek Lisans Tezi", "Doktora Tezi", "Yayımlanmamış Yüksek Lisans Tezi",
        "Yayınlanmamış Doktora Tezi", "Tıpta Uzmanlık Tezi", "Master's Thesis", "PhD Thesis",
    ]
    for _ in range(n_total):
        fam, giv = rng.choice(_TR_NAMES)
        year = rng.randint(2002, 2025)
        uni = rng.choice(unis)
        inst = rng.choice(institutes)
        deg = rng.choice(degrees)
        topic = rng.choice(_TR_THESIS_TOPICS)
        city = uni.split()[0] if uni.split()[0] in ("İstanbul", "Ankara") else rng.choice(["Ankara", "İstanbul", "İzmir", "Bursa", "Konya"])
        tpl = rng.choice(
            [
                f"{fam}, {giv} ({year}). {topic} ({deg}). {uni}, {inst}, {city}.",
                f"{fam}, {giv} ({year}). {topic}. {deg}, {uni} {inst}.",
                f'{fam}, {giv} {year}. "{topic}", {deg}, {uni}, {inst}, {city}.',
                f"{fam}, {giv} ({year}). {topic} [{deg}, {uni}]. YÖK Ulusal Tez Merkezi (Tez No: {rng.randint(400000, 899999)}).",
            ]
        )
        out.append({"text": clean_citation_text(tpl), "label": "thesis", "source": source_tag})
    return out


# Hard negative journal articles: titles contain exclusion-list keywords ("OECD", "Conference",
# "Book", "Patent", "Preprint", "Thesis", "Ministry", "TÜİK", "European Commission", "WHO", "ISBN")
# or journal names contain "Reports" / "Software" — ALL are true peer-reviewed journal articles!
_HARD_NEG_TITLES_EN = [
    "Fiscal policy convergence and productivity growth across OECD countries",
    "A bibliometric analysis of patent citation networks in renewable energy",
    "Impact of European Commission regulatory directives on sustainable finance",
    "Evaluating preprint-to-journal publication rates in biomedical sciences",
    "Long-term clinical outcomes following World Health Organization treatment guidelines",
    "Post-conference consensus recommendations on pediatric cardiology screening",
    "Book review essays and scholarly discourse in modern historiography",
    "Comparing doctoral thesis supervision models across European universities",
    "Assessing National Institute of Standards and Technology cybersecurity frameworks in banking",
    "Food and Agriculture Organization price indices and global inflation dynamics",
    "International Civil Aviation Organization emission targets and airline efficiency",
    "World Economic Forum competitiveness indicators and foreign direct investment",
    "Comparing arXiv preprint revisions against final peer-reviewed journal versions",
    "A systematic review of CST Studio Suite electromagnetic modeling benchmarks",
    "Statistical reliability of patent count indicators in innovation economics",
    "Cross-national comparison of Ministry of Health vaccination campaigns",
    "Analysis of book chapter versus journal article citation longevity in social sciences",
    "Conference attendance patterns and international research collaboration networks",
]

_HARD_NEG_TITLES_TR = [
    "OECD ülkelerinde eğitim harcamaları ve ekonomik büyüme ilişkisi",
    "TÜİK hane halkı bütçe anketi verileriyle gelir dağılımı analizi",
    "T.C. Sağlık Bakanlığı dijital sağlık uygulamalarının hasta memnuniyetine etkisi",
    "T.C. Milli Eğitim Bakanlığı müfredat değişikliklerinin fen başarısına etkisi",
    "Savunma Sanayi Başkanlığı yerlileştirme politikalarının ihracat performansı üzerine etkisi",
    "Türkiye'de yüksek lisans tezi ve doktora tezi yazım süreçlerinde karşılaşılan sorunlar",
    "Uluslararası konferans bildirilerinin dergi makalesine dönüşüm oranlarının incelenmesi",
    "Avrupa Birliği ve European Commission yeşil mutabakat politikalarının Türk sanayisine etkileri",
    "Patent başvuruları ile Ar-Ge harcamaları arasındaki nedensellik ilişkisi",
    "Karayolları Genel Müdürlüğü trafik kaza verilerinin mekansal analizi",
]

_HARD_NEG_JOURNALS = [
    ("Scientific Reports", "10.1038/s41598"),
    ("Journal of Economic Surveys", "10.1111/joes"),
    ("Scientometrics", "10.1007/s11192"),
    ("Research Policy", "10.1016/j.respol"),
    ("Energy Economics", "10.1016/j.eneco"),
    ("Health Policy", "10.1016/j.healthpol"),
    ("IEEE Transactions on Software Engineering", "10.1109/TSE"),
    ("Public Policy & Aging Report", "10.1093/ppar"),
    ("Cell Reports", "10.1016/j.celrep"),
    ("PLOS ONE", "10.1371/journal.pone"),
    ("Journal of Systems and Software", "10.1016/j.jss"),
    ("Sosyoekonomi", "10.17233/sosyoekonomi"),
    ("Ege Akademik Bakış", "10.21121/eab"),
    ("Hacettepe Üniversitesi Eğitim Fakültesi Dergisi", "10.16986/HUJE"),
    ("Türk Kütüphaneciliği", "10.24146/tk"),
    ("İktisat Politikası Araştırmaları Dergisi", "10.26650/JEPR"),
]


def generate_hard_journal_negatives(
    titles_en: list[str],
    titles_tr: list[str],
    n_total: int,
    rng: random.Random,
    source_tag: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for _ in range(n_total):
        is_tr = rng.random() < 0.40
        if is_tr:
            names = rng.sample(_TR_NAMES, rng.randint(1, 3))
            title = rng.choice(titles_tr)
            journal, doi_prefix = rng.choice(_HARD_NEG_JOURNALS[11:])
        else:
            names = rng.sample(_EN_NAMES, rng.randint(1, 4))
            title = rng.choice(titles_en)
            journal, doi_prefix = rng.choice(_HARD_NEG_JOURNALS[:11])
        year = rng.randint(2005, 2025)
        vol = str(rng.randint(1, 65))
        iss = str(rng.randint(1, 12))
        p1 = rng.randint(1, 500)
        pages = f"{p1}-{p1 + rng.randint(6, 28)}"
        doi = f"{doi_prefix}.{year}.{rng.randint(10000, 99999)}"
        rec = render_citation(
            {
                "label": "journal_article",
                "title": title,
                "authors": names,
                "year": year,
                "venue": journal,
                "volume": vol,
                "issue": iss,
                "pages": pages,
                "doi": doi,
                "is_tr": is_tr,
            },
            rng,
        )
        if rec:
            out.append({"text": clean_citation_text(rec), "label": "journal_article", "source": source_tag})
    return out


# ---------------------------------------------------------------------------
# Splitting and dataset assembly
# ---------------------------------------------------------------------------


def split_kaynaklar_by_pdf(records: list[dict[str, Any]], seed: int) -> tuple[list[dict], list[dict], list[dict]]:
    """Split kaynaklar strictly by source_pdf ensuring test PDFs span diverse categories."""
    grouped: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        grouped[r["source_pdf"]].append(r)

    # Hold out a diverse set of real PDFs (~25% of records) covering journals,
    # conferences, books, book chapters, preprints, AND Turkish/EU reports/standards:
    # 156.json (79 refs: journals + EU/FAO/ISO/WHO/TGK reports + book chapters)
    # 150.json (71 refs: journals + conferences + books + book chapters + preprints)
    # 147.json (8 refs: arXiv preprints)
    # Validation PDFs (~15%): 161.json (51 refs) + 157.json (17 refs) + 148.json (10 refs)
    test_pdfs = {"156.json", "150.json", "147.json"}
    val_pdfs = {"161.json", "157.json", "148.json"}
    train_pdfs = set(grouped.keys()) - test_pdfs - val_pdfs

    assert not (train_pdfs & val_pdfs)
    assert not (train_pdfs & test_pdfs)
    assert not (val_pdfs & test_pdfs)

    def collect(pdf_set: set[str]) -> list[dict]:
        out: list[dict] = []
        for p in sorted(pdf_set):
            out.extend(grouped[p])
        return out

    rng = random.Random(seed)
    tr, va, te = collect(train_pdfs), collect(val_pdfs), collect(test_pdfs)
    rng.shuffle(tr)
    rng.shuffle(va)
    rng.shuffle(te)
    return tr, va, te


def write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def verify_dataset(out_dir: Path) -> int:
    required = [
        "train.jsonl",
        "validation.jsonl",
        "test.jsonl",
        "kaynaklar_test.jsonl",
        "unseen_inst_test.jsonl",
        "hard_negatives_test.jsonl",
    ]
    for name in required:
        p = out_dir / name
        if not p.exists():
            print(f"error: missing {p}", file=sys.stderr)
            return 1

    def load(name: str) -> list[dict]:
        recs = []
        with (out_dir / name).open("r", encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                if not line.strip():
                    continue
                obj = json.loads(line)
                errs = validate_record(obj, i)
                if errs:
                    raise RuntimeError(f"{name}: {errs}")
                recs.append(obj)
        return recs

    train = load("train.jsonl")
    val = load("validation.jsonl")
    test = load("test.jsonl")
    k_test = load("kaynaklar_test.jsonl")
    u_test = load("unseen_inst_test.jsonl")
    h_test = load("hard_negatives_test.jsonl")

    # Assert zero kaynaklar source_pdf overlap between train and val/test
    train_pdfs = {r["source_pdf"] for r in train if r.get("source_pdf")}
    val_pdfs = {r["source_pdf"] for r in val if r.get("source_pdf")}
    test_pdfs = {r["source_pdf"] for r in k_test if r.get("source_pdf")}
    assert not (train_pdfs & test_pdfs), f"PDF leakage train/test: {train_pdfs & test_pdfs}"
    assert not (train_pdfs & val_pdfs), f"PDF leakage train/val: {train_pdfs & val_pdfs}"
    assert not (val_pdfs & test_pdfs), f"PDF leakage val/test: {val_pdfs & test_pdfs}"

    # Assert zero exact-text overlap between train and held-out test splits
    train_texts = {_dedup_key(r["text"]) for r in train}
    for split_name, split_recs in [
        ("test", test),
        ("kaynaklar_test", k_test),
        ("unseen_inst_test", u_test),
        ("hard_negatives_test", h_test),
    ]:
        overlap = sum(1 for r in split_recs if _dedup_key(r["text"]) in train_texts)
        assert overlap == 0, f"Exact text leakage in {split_name}: {overlap} duplicates"

    print(f"Dataset verified cleanly in {out_dir}:")
    for name, recs in [
        ("train", train),
        ("validation", val),
        ("test", test),
        ("kaynaklar_test", k_test),
        ("unseen_inst_test", u_test),
        ("hard_negatives_test", h_test),
    ]:
        c = Counter(r["label"] for r in recs)
        summary = ", ".join(f"{lbl}={c[lbl]}" for lbl in LABELS if c[lbl])
        print(f"  {name:20s}: {len(recs):5d}  ({summary})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kaynaklar", type=Path, default=DEFAULT_KAYNAKLAR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    if args.verify:
        return verify_dataset(args.out_dir)

    rng = random.Random(args.seed)
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    print("1. Fetching Crossref & OpenAlex CC0 metadata...")
    cr_raw = fetch_crossref(
        session,
        args.cache_dir,
        targets={
            "journal_article": 1500,
            "conference": 1200,
            "book": 900,
            "book_chapter": 900,
            "thesis": 700,
            "preprint": 800,
            "report": 600,
            "standard": 250,
            "dataset": 200,
        },
    )
    oa_raw = fetch_openalex(session, args.cache_dir)

    print("2. Rendering Crossref & OpenAlex metadata into multi-style citations...")
    rendered_public: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for meta in cr_raw + oa_raw:
        text = render_citation(meta, rng)
        if not text:
            continue
        cleaned = clean_citation_text(text)
        if len(cleaned) < 20:
            continue
        k = _dedup_key(cleaned)
        if k in seen_keys:
            continue
        seen_keys.add(k)
        rendered_public.append(
            {
                "text": cleaned,
                "label": meta["label"],
                "source": meta["source"],
            }
        )
    print(f"  rendered {len(rendered_public)} unique public citations")

    # Split public citations 80 / 10 / 10 stratified by label
    by_label: dict[str, list[dict]] = defaultdict(list)
    for r in rendered_public:
        by_label[r["label"]].append(r)

    pub_train: list[dict] = []
    pub_val: list[dict] = []
    pub_test: list[dict] = []
    for lbl, items in by_label.items():
        rng.shuffle(items)
        n = len(items)
        n_val = max(1, int(n * 0.10))
        n_test = max(1, int(n * 0.10))
        pub_val.extend(items[:n_val])
        pub_test.extend(items[n_val : n_val + n_test])
        pub_train.extend(items[n_val + n_test :])

    print("3. Loading & PDF-splitting real kaynaklar ground truth...")
    kaynaklar = [json.loads(l) for l in args.kaynaklar.open("r", encoding="utf-8") if l.strip()]
    k_train, k_val, k_test = split_kaynaklar_by_pdf(kaynaklar, args.seed)
    print(f"  kaynaklar split: train={len(k_train)}, val={len(k_val)}, test={len(k_test)}")

    print("4. Generating curated templates (patents, TR theses, institutions, hard negatives)...")
    # Disjoint title splits for hard negatives
    en_hard_train, en_hard_test = _HARD_NEG_TITLES_EN[:12], _HARD_NEG_TITLES_EN[12:]
    tr_hard_train, tr_hard_test = _HARD_NEG_TITLES_TR[:6], _HARD_NEG_TITLES_TR[6:]

    synth_train = (
        generate_institutions_and_reports(
            _TRAIN_TR_INSTITUTIONS, _TRAIN_INTL_INSTITUTIONS, _TRAIN_SOFTWARE_STANDARDS, 650, rng, "synth_inst_train"
        )
        + generate_patents(650, rng, "synth_patent_train")
        + generate_turkish_theses(_TR_UNIVERSITIES_TRAIN, 400, rng, "synth_tr_thesis_train")
        + generate_hard_journal_negatives(en_hard_train, tr_hard_train, 320, rng, "hard_neg_train")
    )
    synth_val = (
        generate_institutions_and_reports(
            _TRAIN_TR_INSTITUTIONS, _TRAIN_INTL_INSTITUTIONS, _TRAIN_SOFTWARE_STANDARDS, 90, rng, "synth_inst_val"
        )
        + generate_patents(90, rng, "synth_patent_val")
        + generate_turkish_theses(_TR_UNIVERSITIES_TRAIN, 60, rng, "synth_tr_thesis_val")
        + generate_hard_journal_negatives(en_hard_train, tr_hard_train, 50, rng, "hard_neg_val")
    )
    unseen_inst_test = generate_institutions_and_reports(
        _UNSEEN_TR_INSTITUTIONS, _UNSEEN_INTL_INSTITUTIONS, _UNSEEN_SOFTWARE_STANDARDS, 180, rng, "unseen_inst_test"
    )
    hard_neg_test = generate_hard_journal_negatives(
        en_hard_test, tr_hard_test, 120, rng, "hard_neg_test"
    )
    extra_test = (
        generate_patents(100, rng, "synth_patent_test")
        + generate_turkish_theses(_TR_UNIVERSITIES_TEST, 80, rng, "synth_tr_thesis_test")
    )

    # Deduplicate across splits so test/val never share an exact string with train
    def dedup_against(records: list[dict], forbidden: set[str]) -> list[dict]:
        kept: list[dict] = []
        local_seen: set[str] = set()
        for r in records:
            k = _dedup_key(r["text"])
            if k in forbidden or k in local_seen:
                continue
            local_seen.add(k)
            kept.append(r)
        return kept

    # Upsample real kaynaklar_train 2x (keep clean train keys for leakage check)
    train_base = dedup_against(pub_train + synth_train + k_train, set())
    train_keys = {_dedup_key(r["text"]) for r in train_base}
    train_final = list(train_base) + list(k_train)
    rng.shuffle(train_final)

    val_final = dedup_against(pub_val + synth_val + k_val, train_keys)
    val_keys = train_keys | {_dedup_key(r["text"]) for r in val_final}

    k_test_clean = dedup_against(k_test, val_keys)
    unseen_inst_clean = dedup_against(unseen_inst_test, val_keys)
    hard_neg_clean = dedup_against(hard_neg_test, val_keys)
    pub_test_clean = dedup_against(pub_test + extra_test, val_keys)

    combined_test = pub_test_clean + k_test_clean + unseen_inst_clean + hard_neg_clean
    rng.shuffle(combined_test)

    write_jsonl(args.out_dir / "train.jsonl", train_final)
    write_jsonl(args.out_dir / "validation.jsonl", val_final)
    write_jsonl(args.out_dir / "test.jsonl", combined_test)
    write_jsonl(args.out_dir / "kaynaklar_test.jsonl", k_test_clean)
    write_jsonl(args.out_dir / "unseen_inst_test.jsonl", unseen_inst_clean)
    write_jsonl(args.out_dir / "hard_negatives_test.jsonl", hard_neg_clean)

    stats = {
        "train": len(train_final),
        "validation": len(val_final),
        "test": len(combined_test),
        "kaynaklar_test": len(k_test_clean),
        "unseen_inst_test": len(unseen_inst_clean),
        "hard_negatives_test": len(hard_neg_clean),
        "train_label_counts": dict(Counter(r["label"] for r in train_final)),
        "test_label_counts": dict(Counter(r["label"] for r in combined_test)),
    }
    (args.out_dir / "corpus_stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return verify_dataset(args.out_dir)


if __name__ == "__main__":
    sys.exit(main())
