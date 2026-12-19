# Atf-ı Memnu — Verification Scheduling & Database Ordering Strategy

This document describes how citation verification selects, orders, paces, and executes queries across the 11 academic database verifiers while minimizing rate limits (`429`), protecting daily/hourly quotas, and maximizing **Strong Match** early exits.

All numbers, tiers, and behaviors below reflect the live implementation in:
- [backend/services/db_scheduler.py](backend/services/db_scheduler.py)
- [backend/services/verification_orchestrator.py](backend/services/verification_orchestrator.py)
- [backend/scrapers/rate_limiter.py](backend/scrapers/rate_limiter.py)
- [backend/models/settings.py](backend/models/settings.py)
- [frontend/src/lib/utils/database-order.ts](frontend/src/lib/utils/database-order.ts)
- [frontend/src/lib/components/settings/SettingsPage.tsx](frontend/src/lib/components/settings/SettingsPage.tsx)
- [frontend/src/lib/components/verification/VerificationPage.tsx](frontend/src/lib/components/verification/VerificationPage.tsx)

---

## 1. High-Level Flow

```
  Enabled Databases (from Settings)
                 │
                 ▼
  ┌──────────────────────────────────────────────────────────┐
  │ 1. Pre-Flight Filter (partition_verifiers)               │
  │   • Skip key-less WoS / BASE (cannot search without key) │
  │   • Skip arXiv when citation has no arXiv ID / URL       │
  │   • Emit `db_status: "skipped"` immediately (0 HTTP)     │
  └──────────────────────────────────────────────────────────┘
                 │
                 ▼
  ┌──────────────────────────────────────────────────────────┐
  │ 2. Priority Ordering (database_priority_key)             │
  │   • auto_database_order = True  → key/quota/DOI/parked   │
  │   • auto_database_order = False → user's manual order    │
  └──────────────────────────────────────────────────────────┘
                 │
         ┌───────┴───────────────────────────────┐
         ▼                                       ▼
  Strong Match = ON                       Strong Match = OFF
  (Two-Stage Tiered Probe)                (Single Parallel Pass)
         │                                       │
         ├─ Stage 0 (optional):                  ├─ Interleave slow (≥1.0s)
         │    [arXiv] alone if arXiv ID present  │    & fast (<1.0s) DBs
         ├─ Stage 1 (Fast Core Probe):           ├─ Rotate with exact even
         │    Tier 1 core (2–4 fast uncapped DBs)│    spacing across C sources
         │    capped at max_concurrent_apis      └─ Run all active DBs with
         ├─ Strong match? → Cancel siblings &         api_semaphore(A)
         │    skip all remaining stages (0 HTTP)
         └─ Stage 2 (Fallback on misses only):
              Remaining DBs at full api_semaphore(A)
              (WoS Free / OpenAIRE Anon / S2 Anon
               are protected until Stage 1 misses)
                 │
                 ▼
  Short-Timeout Retry Pass (5 s ceiling)
  for transient timeouts & cleared 429 parks
```

---

## 2. Database Profiles & Rate Limits

Effective per-host pacing configured in [backend/scrapers/rate_limiter.py](backend/scrapers/rate_limiter.py) and per-verifier overrides:

| Database | Key / Credential | Effective Pace | Quota / Constraint | Calls / Source | Overlap Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Crossref** | Optional `polite_pool_email` | `0.35 s` polite / `1.0 s` anon | 3 req/s polite / 1 req/s anon (uncapped) | 1 (DOI) or 1–3 | Gold standard for DOIs & journals |
| **OpenAlex** | Recommended free API key | `0.15 s` (~6.6 req/s) | **$1/day** (~1,000 searches) keyed vs **$0.10/day** (~100) anon; **DOI lookups free** | 1 (free DOI) or 1 | Broadest multidisciplinary index; daily search budget |
| **OpenAIRE** | Optional refresh token | `0.50 s` authed / `1.0 s` anon | **7,200/hr** authed vs **60/hr** anon | 1–2 | Covers Europe PMC, PubMed, arXiv & many BASE repos |
| **Web of Science** | **Mandatory** (`starter_free` or `starter_institutional`) | `0.21 s` inst / `1.0 s` free | **5,000/day** inst vs **50/day** free | 1–3 | Peer-reviewed Core Collection |
| **Semantic Scholar** | Optional API key | `1.0 s` | Dedicated 1 req/s keyed vs **shared global pool** anon (5-min park on 429) | 1–2 | Strong CS/STEM/AI coverage |
| **BASE** | **Mandatory** API key | `1.0 s` | 1 req/s spec | 1–3 | ~470M OA repository docs; non-English / grey lit |
| **TRDizin** | None | `0.50 s` | 2 req/s polite | 1 | Unique Turkish academic journal coverage |
| **Europe PMC** | None | `0.50 s` | 2 req/s polite, uncapped | 1–2 | Biomedical mirror of PubMed + OA full-text |
| **Open Library** | None | `0.60 s` | ~1.6 req/s (~100/min) | 1 | Unique books & monographs coverage |
| **PubMed** | Optional NCBI key | `0.105 s` keyed / `0.40 s` anon | 10 req/s keyed / 3 req/s anon | **2–6** (`esearch` + `esummary`) | Almost fully covered by OpenAIRE + Europe PMC |
| **arXiv** | None | `3.0 s` | ≤1 req / 3 s | 1 (ID-only) | Only runs when citation has an arXiv ID/URL |

---

## 3. Pre-Flight Filtering

Before ordering or rotation, `partition_verifiers()` splits enabled databases into `(active, pre_skipped)`:

1. **Key-required databases without a key (`wos`, `base`)**:
   Excluded from `active` and immediately reported as `db_status: "skipped"` (0 HTTP calls). This prevents them from taking a Top-5 slot or skewing the active count `N` used in rotation math.
2. **Conditional `arxiv`**:
   Because [backend/verifiers/arxiv.py](backend/verifiers/arxiv.py) only performs `id_list` lookups (and `exclusion-list.tsv` excludes arXiv preprints by default), `arxiv` is only placed in `active` when `extract_arxiv_id()` finds an arXiv ID or URL on the source. Otherwise it is pre-skipped immediately.
3. **Active 429 / Quota Parks**:
   At runtime, `build_execution_plan()` checks `_db_park_cleared(db_id)` (`rate_limiter.parked_remaining(host) <= 0`). Any currently parked host is demoted to the tail so it never occupies a Stage-1 slot.

---

## 4. Dynamic Key-Aware Priority Tiers (`auto_database_order`)

When `auto_database_order` is enabled (**default: `True`**), databases are ranked by `(park_bucket, tier, sub_priority)`:

| Tier | Role | Databases & Conditions |
| :--- | :--- | :--- |
| **Tier 0** | Direct arXiv ID fast-path | `arxiv` *(only when the citation has an arXiv ID/URL)* |
| **Tier 1** | Fast, high-yield, uncapped / high-quota core *(Stage-1 probe)* | `Crossref`; `OpenAIRE` *(if refresh token configured)*; `WoS` *(if `starter_institutional`)* |
| **Tier 2** | High-yield keyed fallbacks *(head of Stage 2)* | `OpenAlex` *(if API key configured — $1/day ≈ 1,000 searches + free DOI)*; `Semantic Scholar` *(if keyed)* and `BASE` *(if keyed)*. `S2` leads `BASE` when OpenAIRE is authenticated (distinct CS/STEM coverage); `BASE` leads `S2` when OpenAIRE is unauthenticated (picks up repository coverage). |
| **Tier 3** | High-value, scarce/fragile quota *(protected from Stage-1 bursts)* | `WoS (starter_free)` (50/day) → `OpenAlex (anonymous)` ($0.10/day ≈ 100 searches + free DOI) → `OpenAIRE (anonymous)` (60/hr) → `Semantic Scholar (anonymous)` (shared pool) |
| **Tier 4** | Fast, uncapped free DBs | When OpenAIRE is **anonymous** (or source has a DOI): `Europe PMC` → `TRDizin` → `Open Library`.<br>When OpenAIRE is **authenticated** (no DOI): `TRDizin` → `Open Library` → `Europe PMC` *(demoted since OpenAIRE already covers it)*. |
| **Tier 5** | High-overlap, multi-request fallback | `PubMed` *(2–6 HTTP calls/source; covered by OpenAIRE + Europe PMC + Crossref + OpenAlex)* |
| **Tier 6–7** | Conditional / Unusable *(Settings display only)* | `arXiv` (when no ID), key-less `BASE`, key-less `WoS` |

### Concrete Orders by Credential Profile

| Profile | Stage 1 (Core Probe) | Stage 2 (Fallback Order) |
| :--- | :--- | :--- |
| **All Keys** *(Polite + OpenAlex + OpenAIRE + WoS Inst + S2 + BASE)* | `Crossref`, `OpenAIRE`, `WoS (Inst)` | `OpenAlex`, `Semantic Scholar`, `BASE`, `TRDizin`, `Open Library`, `Europe PMC`, `PubMed` |
| **OpenAIRE + S2 + BASE** *(no OpenAlex/WoS key)* | `Crossref`, `OpenAIRE` | `Semantic Scholar`, `BASE`, `OpenAlex (Anon)`, `TRDizin`, `Open Library`, `Europe PMC`, `PubMed` |
| **WoS Free (50/day) + S2 Key** *(no OpenAlex key)* | `Crossref` | `Semantic Scholar`, `WoS (Free)`, `OpenAlex (Anon)`, `OpenAIRE (Anon)`, `Europe PMC`, `TRDizin`, `Open Library`, `PubMed` |
| **BASE Key Only** | `Crossref` | `BASE`, `OpenAlex (Anon)`, `OpenAIRE (Anon)`, `S2 (Anon)`, `Europe PMC`, `TRDizin`, `Open Library`, `PubMed` |
| **No Keys (Anonymous)** | `Crossref` | `OpenAlex (Anon)`, `OpenAIRE (Anon)`, `S2 (Anon)`, `Europe PMC`, `TRDizin`, `Open Library`, `PubMed` |

When `auto_database_order` is toggled **OFF** in Settings, the user's saved drag-and-drop order is preserved verbatim (while pre-flight filtering of key-less WoS/BASE and ID-less arXiv still applies).

---

## 5. Concurrency Procedure (`max_concurrent_sources_per_pdf` × `max_concurrent_apis`)

Let `C = max_concurrent_sources_per_pdf` (default `3`, range `1–20`), `A = max_concurrent_apis` (default `5`, range `1–20`), and `N = len(active)`.

### Mode A: Strong Match **ON** — Two-Stage Tiered Probe (No Full-List Rotation)

Because `asyncio.Semaphore(A)` launches the first `A` tasks simultaneously at `t = 0`, Strong Match cannot cancel requests already in flight inside the first window — and rotating across all `N` databases would push low-yield databases into the first window for most concurrent sources.

Instead, each source runs sequential stages with **no full-list rotation**:

1. **Stage 0 (arXiv fast-path, optional):** If the source has an arXiv ID, query `[arXiv]` alone first. A Strong Match immediately skips every other DB.
2. **Stage 1 (Fast Core Probe):**
   - With `auto_database_order = True`: launches Tier-1 core DBs (`Crossref`, plus authenticated `OpenAIRE` and/or `WoS Institutional`), capped at `A`. Keeping daily-budgeted `OpenAlex` out of Stage 1 avoids burning its $0.10/day (anon) or $1/day (keyed) search budget on easy citations that Crossref/OpenAIRE resolve for free. (If the user disabled all Tier-1 DBs, falls back to the first `min(2, A)` active DBs.)
   - With `auto_database_order = False`: launches the first `min(3, A)` active DBs in the user's manual order.
   - If any verifier returns a Strong Match (`score >= 1.0` and `classify_decision == "valid"`, i.e., `title_similarity >= 0.85` plus matching authors and venue/journal), remaining in-flight tasks in Stage 1 are cancelled and **all Stage-2 databases are emitted as `skipped` with zero HTTP calls and zero quota spent**.
3. **Stage 2 (Full-Width Fallback):**
   - Runs **only on Stage-1 misses** (~15–30% of citations) using the full `api_semaphore(A)`.
   - Protects `OpenAlex` ($1/day keyed or $0.10/day anon), `WoS Free` (50/day), `OpenAIRE Anon` (60/hr), and `Semantic Scholar Anon` (shared 429 pool) from being burned on easy citations while placing keyed `OpenAlex` first in Stage 2 to rescue hard misses.

### Mode B: Strong Match **OFF** — Interleaved Even-Spaced Rotation

When Strong Match is OFF, every active database must be queried for every source, so the goal shifts to flattening per-host bursts across concurrent sources:

1. **Slow/Fast Ring Interleaving (`interleave_slow_and_fast`):**
   Databases with effective pace `≥ 1.0 s` (`Crossref anon`, `OpenAIRE anon`, `Semantic Scholar`, `BASE`, `WoS free`, `arXiv`) are evenly distributed among fast (`< 1.0 s`) databases around the circular ring so slow databases never clump inside the same `A`-slot window.
2. **Exact Even-Spaced Rotation (`rotate_evenly`):**
   ```python
   if concurrency <= n:
       offset = ((source_index % concurrency) * n) // concurrency
   else:
       offset = source_index % n
   ```
   - Avoids the integer-truncation clumping of `stride = N // C` (e.g., for `N = 8, C = 3`, `8 // 3 = 2` gave offsets `0, 2, 4`, hitting DB #4 three times; exact spacing gives `0, 2, 5`, guaranteeing `≤ 2` concurrent hits per DB).
   - Adapts automatically to any user concurrency setting:
     - `C = 1`: `offset = 0` (no rotation).
     - `1 < C ≤ N`: exact equal spacing around the ring.
     - `C > N`: round-robin `source_index % N`.

---

## 6. UI & Settings Synchronization

- **Settings Page (`SettingsPage.tsx`):** Includes an **Auto-Optimize Order by API Keys** toggle (`auto_database_order`, default `true`). When ON, the database list renders live in the exact auto-optimized order via [database-order.ts](frontend/src/lib/utils/database-order.ts) (reacting immediately as keys/tiers/email change) and locks drag-and-drop; toggling it OFF restores the user's saved manual order and re-enables drag-and-drop.
- **Verification Page (`VerificationPage.tsx`):** Derives `enabledDatabases` using the same `sortDatabasesForAutoOrder()` helper whenever `auto_database_order` is enabled, keeping both **progress dots** (`SourceCard.tsx`) and the **detail panel database list** (`VerificationDetailPanel.tsx`) aligned with Settings.
