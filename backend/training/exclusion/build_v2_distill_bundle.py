"""Build Exclusion v2 expanded dataset + unlabeled real-PDF distillation pool.

Strictly zero leakage into any test split (`kaynaklar_test`, `hard_negatives_test`,
`unseen_inst_test`, `test`, `app_cache_test`).

Adds:
  1. Realistic PDF/OCR/style noise augmentations of existing `train` rows (~3,000 rows)
  2. Targeted hard conference-acronym vs. journal-acronym examples (~1,800 rows)
  3. Targeted Turkish & English book vs. book-chapter examples (~1,000 rows)
  4. Unlabeled real PDF citations from `output/cache` EXCLUDING all 208 `app_cache_test`
     citations (~529 real citations) for Teacher -> Student KL distillation.
  5. `citeparse-32m-int8` structural prefix `[vol=... iss=... pg=...]` on every row.

Outputs:
  `backend/training/exclusion/data/exclusion_v2_distill_bundle.zip`
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
BACKEND_ROOT = REPO_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from backend.training.exclusion.build_option5_dataset import (  # noqa: E402
    CITEPARSE_INT8_DIR,
    structural_prefix,
)
from backend.training.scripts.bench_citeparse import (  # noqa: E402
    CiteparseOnnxPipeline,
    DEFAULT_APP_CACHE_DIR,
    _map_db_doc_type,
)

OUT_DIR = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "dataset_v2_distill"
BUNDLE_ZIP = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "exclusion_v2_distill_bundle.zip"
SEED = 20261215


# ---------------------------------------------------------------------------
# Realistic PDF noise augmentor (applied ONLY to train split!)
# ---------------------------------------------------------------------------


def inject_pdf_noise(text: str, rng: random.Random) -> str:
    t = text
    # 1. Optional reference number prefix
    if rng.random() < 0.35 and not re.match(r"^\s*(?:\[\d+\]|\d+[.)\-])", t):
        n = rng.randint(1, 140)
        t = rng.choice([f"[{n}] ", f"{n}. ", f"{n}- "]) + t
    # 2. Curly quotes / Turkish quotes / remove quotes
    r = rng.random()
    if r < 0.25:
        t = t.replace('"', "“", 1).replace('"', "”", 1)
    elif r < 0.45:
        t = t.replace('"', "").replace("“", "").replace("”", "")
    # 3. Hyphen / en-dash / OCR line-wrap space
    if rng.random() < 0.30:
        t = t.replace("-", "–", 1)
    if rng.random() < 0.25 and "10." in t:
        t = t.replace("doi.org/", "doi.org/ ", 1)
    if rng.random() < 0.25:
        t = re.sub(r"\b(\w{4,})-(\w{4,})\b", r"\1- \2", t, count=1)
    # 4. Connector style swaps
    if rng.random() < 0.25:
        t = re.sub(r"\s*&\s*", rng.choice([" and ", " ve ", ", "]), t, count=1)
    if rng.random() < 0.20:
        t = re.sub(r"\bet al\.", rng.choice(["vd.", "et al"]), t, count=1)
    # 5. Drop trailing DOI/URL occasionally so model learns venue/structure cues
    if rng.random() < 0.35:
        t = re.sub(r"\s*(?:https?://\S+|doi:\s*10\.\S+)\s*\.?$", "", t, flags=re.IGNORECASE).strip()
    return t


# ---------------------------------------------------------------------------
# Targeted hard-case generators (Conference vs Journal, Book vs Book Chapter)
# ---------------------------------------------------------------------------

_AUTHORS_EN = [
    "Smith, J., & Doe, A.",
    "K. He, X. Zhang, S. Ren, and J. Sun",
    "Vaswani, A., Shazeer, N., Parmar, N., et al.",
    "Chen, L., Wang, Y., & Liu, M.",
    "Brown, T., Mann, B., Ryder, N., et al.",
    "G. Hinton, L. Deng, D. Yu, and G. E. Dahl",
    "Radford, A., Narasimhan, K., Salimans, T., & Sutskever, I.",
    "Devlin, J., Chang, M.-W., Lee, K., & Toutanova, K.",
    "L. Zhang, H. Wu, and K. Li",
    "M. Carrière, F. Chazal, Y. Ike, and S. Oudot",
    "A. Graves, S. Fernández, F. Gomez, and J. Schmidhuber",
    "S. Hochreiter and J. Schmidhuber",
]

_AUTHORS_TR = [
    "Yılmaz, A. ve Kaya, M.",
    "Demir, S., Çelik, H. ve Şahin, E.",
    "Arslan, H., Karaca, İ., Öztel, A.",
    "Öztürk, F. vd.",
    "Aydın, K. ve Yıldırım, B.",
    "Korkmaz, T.",
    "Aksoy, G. ve Polat, N.",
    "Çakır, H.",
    "Mücevher, M. H.",
    "Sancar, S.",
]

_TITLES_EN = [
    "Deep residual learning for visual recognition",
    "Attention mechanisms in structured sequence modeling",
    "Topological data analysis for medical imaging",
    "A comprehensive survey of continual learning",
    "Contrastive representation learning for clinical notes",
    "Robust optimization under distribution shift",
    "Graph neural networks for molecular property prediction",
    "Efficient transformer inference on edge CPUs",
    "Automated segmentation of anatomical structures in CBCT",
    "Benchmarking legal language understanding in multilingual corpora",
    "Stability of multiparameter persistence modules",
    "Self-supervised speech representation learning",
    "Evaluating calibration of neural text classifiers",
    "Scalable vectorization of topological descriptors",
]

_TITLES_TR = [
    "Derin öğrenme tabanlı tıbbi görüntü bölütleme",
    "Türkiye'de engelli istihdam politikalarının değerlendirilmesi",
    "Nitel araştırmalarda geçerlilik ve güvenilirlik yöntemleri",
    "Yüksek boyutlu verilerde topolojik veri analizi uygulamaları",
    "Türkçe metin sınıflandırmada dönüştürücü modellerin karşılaştırılması",
    "Gıda güvenliği ve mikrobiyolojik risk değerlendirmesi",
    "Akademik kaynakça doğrulama sistemleri için hibrit bir yaklaşım",
    "Kent planlama açısından uzaktan çalışma modelleri",
    "Sürdürülebilir tarım ve iklim değişikliği uyumu",
    "Sosyal bilimlerde nitel araştırma yöntemleri ve analiz",
]

# Short/acronym & journal-like conference venues (the #1 real-PDF failure mode!)
_CONF_VENUES = [
    "ACL", "EMNLP", "NAACL", "COLING", "EACL", "Findings of ACL", "Findings of EMNLP",
    "NeurIPS", "NIPS", "Advances in Neural Information Processing Systems",
    "ICML", "ICLR", "CVPR", "ICCV", "ECCV", "WACV", "BMVC", "AAAI", "IJCAI",
    "KDD", "SIGIR", "WWW", "CHI", "ICRA", "IROS", "ICASSP", "INTERSPEECH", "MICCAI",
    "PMLR", "Proc. CVPR", "Proc. ICML", "Proc. IEEE CVPR", "Proc. ACM SIGKDD",
    "Proceedings of the IEEE/CVF Conference on Computer Vision and Pattern Recognition",
    "Proceedings of the Annual Meeting of the Association for Computational Linguistics",
    "IEEE International Conference on Acoustics, Speech and Signal Processing",
    "Lecture Notes in Computer Science",
]

_CONF_VENUES_TR = [
    "Ulusal Matematik Sempozyumu",
    "Uluslararası Bilgisayar Bilimleri ve Mühendisliği Konferansı (UBMK)",
    "IEEE Sinyal İşleme ve İletişim Uygulamaları Kurultayı (SİU)",
    "Ulusal Yapay Zeka ve Veri Bilimi Kongresi",
    "Uluslararası Sosyal Bilimler Sempozyumu Bildiri Kitabı",
    "Türkiye Bilişim Vakfı Bilgisayar Bilimleri ve Mühendisliği Sempozyumu",
    "Ulusal Gıda Mühendisliği Kongresi Tam Metin Bildiriler",
]

# Acronym & abbreviated journals (hard negatives so conference acronyms don't cause JFE!)
_JOURNAL_VENUES = [
    "IEEE TPAMI", "IEEE TNNLS", "IEEE TMI", "IEEE TIP", "IEEE TKDE", "IEEE TGRS",
    "IEEE Trans. Pattern Anal. Mach. Intell.", "IEEE Trans. Med. Imaging", "IEEE Access",
    "ACM CSUR", "ACM TOG", "ACM TOIS", "JMLR", "TACL", "J. Mach. Learn. Res.",
    "J. Dent.", "Expert Syst. Appl.", "Artif. Intell.", "Pattern Recognit.",
    "Nature", "Science", "Nature Medicine", "Nature Communications", "PLoS ONE",
    "The Lancet", "BMJ", "JAMA", "Cell", "PNAS", "Bioinformatics",
    "Comput. Biol. Med.", "Med. Image Anal.", "Neural Netw.", "Inf. Sci.",
]

_JOURNAL_VENUES_TR = [
    "Pamukkale Üniversitesi Sosyal Bilimler Enstitüsü Dergisi",
    "Dokuz Eylül Üniversitesi İktisadi ve İdari Bilimler Fakültesi Dergisi",
    "İstanbul Gelişim Üniversitesi Sosyal Bilimler Dergisi",
    "Gazi Üniversitesi Mühendislik Mimarlık Fakültesi Dergisi",
    "Türk Kütüphaneciliği",
    "İnsan Hakları Yıllığı",
    "Doğu Batı",
    "Süleyman Demirel Üniversitesi İktisadi ve İdari Bilimler Fakültesi Dergisi",
]

_PUBLISHERS_EN = [
    ("Cambridge University Press", "Cambridge, UK"),
    ("Oxford University Press", "Oxford"),
    ("MIT Press", "Cambridge, MA"),
    ("Springer", "Berlin, Heidelberg"),
    ("Springer Science & Business Media", "New York"),
    ("Routledge", "London, New York"),
    ("Wiley", "Hoboken, NJ"),
    ("Elsevier", "Amsterdam"),
    ("Sage Publications", "Thousand Oaks, CA"),
    ("Pearson Education Limited", "Edinburgh"),
    ("CRC Press", "Boca Raton, FL"),
    ("Academic Press", "London"),
]

_PUBLISHERS_TR = [
    ("İletişim Yayınları", "İstanbul"),
    ("Metis Yayınları", "İstanbul"),
    ("Ayrıntı Yayınları", "İstanbul"),
    ("Koç Üniversitesi Yayınları", "İstanbul"),
    ("Bağlam Yayıncılık", "İstanbul"),
    ("Seçkin Yayıncılık", "Ankara"),
    ("Anı Yayıncılık", "Ankara"),
    ("Pegem Akademi", "Ankara"),
    ("Nobel Akademik Yayıncılık", "Ankara"),
    ("Siyasal Kitabevi", "Ankara"),
    ("Phoenix Yayınevi", "Ankara"),
]

_BOOK_TITLES_EN = [
    "Algebraic Topology",
    "Deep Learning",
    "Pattern Recognition and Machine Learning",
    "Introduction to Statistical Learning",
    "Handbook of Computer Vision Metrics",
    "Scale Development: Theory and Applications",
    "Food Analysis",
    "Regulatory Toxicology",
    "Higher-Order Systems",
    "Nanoinformatics",
    "Cultures of Masculinity",
    "The Social Construction of Difference",
]

_BOOK_TITLES_TR = [
    "Sosyal Bilimlerde Araştırma Yöntemleri",
    "Nitel Araştırmalarda Analiz",
    "Sakatlık Çalışmaları: Sosyal Bilimlerden Bakmak",
    "Engellilik ve Ayrımcılık: Temel Metinler",
    "Toplumsal Cinsiyet ve İktidar",
    "Çalışma ve Endüstri Sosyolojisi",
    "Türkiye'nin Kırsal Mimarisi",
]


def generate_targeted_examples(rng: random.Random) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []

    # 1. Conference examples (English + Turkish, including journal-like volume/pages & bare acronyms)
    for _ in range(900):
        yr = rng.randint(2005, 2025)
        p1 = rng.randint(1, 35000)
        p2 = p1 + rng.randint(4, 18)
        if rng.random() < 0.72:
            au = rng.choice(_AUTHORS_EN)
            ti = rng.choice(_TITLES_EN)
            vn = rng.choice(_CONF_VENUES)
            style = rng.randint(0, 5)
            if style == 0:
                txt = f'{au} ({yr}). "{ti}", {vn} {yr}, {p1}–{p2}.'
            elif style == 1:
                txt = f'{au}. {yr}. “{ti}”, {vn} {yr}.'
            elif style == 2:
                vol = rng.randint(25, 40)
                txt = f'{au} ({yr}). "{ti}". {vn}, {vol}, {p1}–{p2}.'
            elif style == 3:
                txt = f'{au}, "{ti}," in {vn}, {yr}, pp. {p1}-{p2}.'
            elif style == 4:
                txt = f'{au} ({yr}). {ti}. {vn} {yr}, pp. {p1}–{p2}.'
            else:
                txt = f'{au}. {yr}. {ti}. In {vn} (Vol. {rng.randint(1, 200)}, pp. {p1}-{p2}). PMLR.'
        else:
            au = rng.choice(_AUTHORS_TR)
            ti = rng.choice(_TITLES_TR)
            vn = rng.choice(_CONF_VENUES_TR)
            style = rng.randint(0, 2)
            if style == 0:
                txt = f'{au} ({yr}). "{ti}". İçinde {vn} (s. {p1}-{p2}).'
            elif style == 1:
                txt = f'{au} {yr}. "{ti}", {vn}, {p1}-{p2}.'
            else:
                txt = f'{au} ({yr}). {ti}. {vn}, C. 1, s. {p1}-{p2}.'
        out.append({"text": inject_pdf_noise(txt, rng), "label": "conference", "source": "synth_v2_conf"})

    # 2. Hard Journal Acronym & Abbreviated Journal Negatives
    for _ in range(650):
        yr = rng.randint(1998, 2025)
        vol = rng.randint(1, 160)
        iss = rng.randint(1, 12)
        p1 = rng.randint(1, 1500)
        p2 = p1 + rng.randint(5, 30)
        if rng.random() < 0.70:
            au = rng.choice(_AUTHORS_EN)
            ti = rng.choice(_TITLES_EN)
            jn = rng.choice(_JOURNAL_VENUES)
            style = rng.randint(0, 4)
            if style == 0:
                txt = f'{au} ({yr}). “{ti}”, {jn}.'
            elif style == 1:
                txt = f'{au}, "{ti}," {jn}, vol. {vol}, no. {iss}, pp. {p1}-{p2}, {yr}.'
            elif style == 2:
                txt = f'{au} ({yr}). {ti}. {jn}, {vol}({iss}), {p1}-{p2}.'
            elif style == 3:
                txt = f'{au}. {yr}. "{ti}", {jn}, {vol}, {p1}-{p2}.'
            else:
                txt = f'{au} ({yr}). {ti}. {jn} {vol}:{p1}-{p2}.'
        else:
            au = rng.choice(_AUTHORS_TR)
            ti = rng.choice(_TITLES_TR)
            jn = rng.choice(_JOURNAL_VENUES_TR)
            style = rng.randint(0, 2)
            if style == 0:
                txt = f'{au} {yr}. "{ti}", {jn}, {vol}({iss}), {p1}-{p2}.'
            elif style == 1:
                txt = f'{au} ({yr}). {ti}. {jn}, {vol}, {p1}-{p2}.'
            else:
                txt = f'{au} {yr}. "{ti}", {jn}.'
        out.append({"text": inject_pdf_noise(txt, rng), "label": "journal_article", "source": "synth_v2_journal"})

    # 3. Books (EN + TR, including Springer monographs with volume numbers & editions)
    for _ in range(550):
        yr = rng.randint(1980, 2025)
        ed = rng.randint(1, 7)
        if rng.random() < 0.60:
            au = rng.choice(_AUTHORS_EN)
            bt = rng.choice(_BOOK_TITLES_EN)
            pub, city = rng.choice(_PUBLISHERS_EN)
            style = rng.randint(0, 4)
            if style == 0:
                txt = f'{au} ({yr}). {bt} ({ed}th ed.). {city}: {pub}.'
            elif style == 1:
                txt = f'{au}. {yr}. "{bt}". {pub}.'
            elif style == 2:
                txt = f'{au} ({yr}). "{bt}" (Vol. {rng.randint(1, 150)}). {pub}.'
            elif style == 3:
                txt = f'{au} {yr}. "{bt} {pub.lower()}". {city}, {rng.randint(100, 600)}.'
            else:
                txt = f'{au} ({yr}). {bt}. {pub}, {city}. ISBN 978-0-{rng.randint(100,999)}-{rng.randint(10000,99999)}-{rng.randint(0,9)}.'
        else:
            au = rng.choice(_AUTHORS_TR)
            bt = rng.choice(_BOOK_TITLES_TR)
            pub, city = rng.choice(_PUBLISHERS_TR)
            style = rng.randint(0, 2)
            if style == 0:
                txt = f'{au} {yr}. {bt} ({ed}. Basım). {city}: {pub}.'
            elif style == 1:
                txt = f'{au} ({yr}). {bt} ({ed}. Baskı). {city}: {pub}.'
            else:
                txt = f'{au} {yr}. {bt}. {pub}.'
        out.append({"text": inject_pdf_noise(txt, rng), "label": "book", "source": "synth_v2_book"})

    # 4. Book Chapters (EN + TR)
    for _ in range(550):
        yr = rng.randint(1990, 2025)
        p1 = rng.randint(1, 300)
        p2 = p1 + rng.randint(10, 45)
        ch = rng.randint(1, 20)
        if rng.random() < 0.60:
            au = rng.choice(_AUTHORS_EN)
            ti = rng.choice(_TITLES_EN)
            bt = rng.choice(_BOOK_TITLES_EN)
            ed_au = rng.choice(_AUTHORS_EN)
            pub, city = rng.choice(_PUBLISHERS_EN)
            style = rng.randint(0, 4)
            if style == 0:
                txt = f'{au} ({yr}). {ti}. In {ed_au} (Eds.), {bt} (pp. {p1}–{p2}). {pub}.'
            elif style == 1:
                txt = f'{au}. {yr}. {ti}. Ch. {ch}. In: {ed_au} (ed) {bt}, {pub}, {city}.'
            elif style == 2:
                txt = f'{au} ({yr}). {ti}. Chapter in book: {bt}. {pub}. https://doi.org/10.1007/978-3-030-{rng.randint(10000,99999)}-4_{ch}'
            elif style == 3:
                txt = f'{au} {yr}. "{ti}". İçinde {bt} (ss. {p1}–{p2}). {pub}.'
            else:
                txt = f'{au} ({yr}). "{ti}". {bt} içinde. Editörler: {ed_au}. {city}: {pub}.'
        else:
            au = rng.choice(_AUTHORS_TR)
            ti = rng.choice(_TITLES_TR)
            bt = rng.choice(_BOOK_TITLES_TR)
            ed_au = rng.choice(_AUTHORS_TR)
            pub, city = rng.choice(_PUBLISHERS_TR)
            style = rng.randint(0, 2)
            if style == 0:
                txt = f'{au} {yr}. "{ti}". {bt} içinde. Derleyenler: {ed_au}. {city}: {pub}.'
            elif style == 1:
                txt = f'{au} ({yr}). "{ti}". İçinde {bt} (ss. {p1}-{p2}). {city}: {pub}.'
            else:
                txt = f'{au} {yr}. {ti}. Bölüm {ch}. Editör: {ed_au}. {bt}. {pub}.'
        out.append({"text": inject_pdf_noise(txt, rng), "label": "book_chapter", "source": "synth_v2_chapter"})

    return out


def extract_unlabeled_app_cache(cache_dir: Path) -> list[dict[str, str]]:
    """Extract real PDF citations from app cache that are NOT in `app_cache_test` (zero leakage)."""
    unlabeled: list[dict[str, str]] = []
    if not cache_dir.exists():
        return unlabeled
    seen_texts: set[str] = set()
    for vf in sorted(cache_dir.glob("verify_*.json")):
        pdf_id = vf.stem.removeprefix("verify_")
        sf = cache_dir / f"{pdf_id}.json"
        if not sf.exists():
            continue
        sources = {s["id"]: s["text"] for s in json.loads(sf.read_text(encoding="utf-8")).get("sources", [])}
        vdata = json.loads(vf.read_text(encoding="utf-8"))
        # Skip anything that made it into `app_cache_test` (status == high AND mapped document_type)
        test_sids: set[str] = set()
        for sid, entry in vdata.items():
            if entry.get("status") == "high":
                best = next((r for r in entry.get("all_results", []) if r.get("best_match")), None) or (entry.get("all_results") or [None])[0]
                if best and _map_db_doc_type(best.get("document_type")) is not None:
                    test_sids.add(sid)
        for sid, raw in sources.items():
            if sid in test_sids:
                continue
            txt = " ".join((raw or "").split()).strip()
            if len(txt) < 15 or txt in seen_texts:
                continue
            seen_texts.add(txt)
            unlabeled.append({"text": txt, "label": "unlabeled", "source": "app_cache_unlabeled"})
    return unlabeled


def main() -> int:
    t0 = time.perf_counter()
    rng = random.Random(SEED)
    threads = min(4, max(1, (os.cpu_count() or 2) // 2))
    citeparse = CiteparseOnnxPipeline(CITEPARSE_INT8_DIR, threads=threads)

    # Load existing v2 splits (already have text_struct!)
    v2_dir = REPO_ROOT / "backend" / "training" / "exclusion" / "data" / "dataset_v2"
    existing_train = [json.loads(l) for l in (v2_dir / "train.jsonl").open(encoding="utf-8") if l.strip()]

    # 1. Build new augmented + targeted training records
    new_train_raw: list[dict[str, str]] = []
    # 1a. Noisy copies of 35% of existing train + 3x noisy copies of all real `kaynaklar` train rows
    for r in existing_train:
        if "kaynaklar" in r.get("source", ""):
            for _ in range(3):
                new_train_raw.append({
                    "text": inject_pdf_noise(r["text"], rng),
                    "label": r["label"],
                    "source": "aug_kaynaklar",
                })
        elif rng.random() < 0.28:
            new_train_raw.append({
                "text": inject_pdf_noise(r["text"], rng),
                "label": r["label"],
                "source": "aug_noise",
            })

    # 1b. Targeted hard cases (conference acronyms, journal acronyms, TR/EN books & chapters)
    targeted = generate_targeted_examples(rng)
    new_train_raw.extend(targeted)

    # 2. Unlabeled real PDF citations from app cache (strictly disjoint from app_cache_test)
    unlabeled_real = extract_unlabeled_app_cache(DEFAULT_APP_CACHE_DIR)
    print(
        f"Existing train={len(existing_train)}, new_aug+targeted={len(new_train_raw)}, "
        f"unlabeled_real_cache={len(unlabeled_real)}",
        flush=True,
    )

    # Enrich new_train_raw and unlabeled_real with citeparse-32m-int8 structural prefixes
    def enrich(recs: list[dict[str, str]], tag: str) -> list[dict[str, Any]]:
        out = []
        t1 = time.perf_counter()
        for i, r in enumerate(recs, 1):
            sp = citeparse.predict_spans(r["text"])
            pref = structural_prefix(sp)
            out.append({
                "text": r["text"],
                "text_struct": f"{pref} {r['text']}",
                "label": r["label"],
                "source": r["source"],
            })
            if i % 2000 == 0:
                print(f"  [{tag}] {i}/{len(recs)} ({i/(time.perf_counter()-t1):.0f} refs/s)", flush=True)
        return out

    enriched_new = enrich(new_train_raw, "train_aug")
    enriched_unlabeled = enrich(unlabeled_real, "unlabeled")

    full_train_v2 = existing_train + enriched_new
    rng.shuffle(full_train_v2)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # Write train_v2 and unlabeled_real, copy unchanged val & 5 test splits
    with (OUT_DIR / "train_v2.jsonl").open("w", encoding="utf-8") as f:
        for r in full_train_v2:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with (OUT_DIR / "unlabeled_real.jsonl").open("w", encoding="utf-8") as f:
        for r in enriched_unlabeled:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    for sf in ("validation.jsonl", "test.jsonl", "kaynaklar_test.jsonl", "unseen_inst_test.jsonl", "hard_negatives_test.jsonl", "app_cache_test.jsonl"):
        (OUT_DIR / sf).write_bytes((v2_dir / sf).read_bytes())

    with zipfile.ZipFile(BUNDLE_ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in sorted(OUT_DIR.glob("*.jsonl")):
            zf.write(p, arcname=f"dataset_v2_distill/{p.name}")

    print(
        f"Saved {BUNDLE_ZIP} ({BUNDLE_ZIP.stat().st_size / (1024*1024):.2f} MB) | "
        f"train_v2={len(full_train_v2)} | unlabeled_real={len(enriched_unlabeled)} | "
        f"total time={time.perf_counter()-t0:.1f}s",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
