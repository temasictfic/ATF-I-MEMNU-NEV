from typing import Literal

from config import settings as app_config
from pydantic import BaseModel, Field


DEFAULT_EXCLUSION_LIST_URL = (
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vS-DWUY4jAnn2b-DSVeLw7-kVT3pE77ZP-lnP47yt73WojeJJuUTmUPDoxLQQ3lIc0kvdUV8c87fWAY/pub?gid=355872624&single=true&output=tsv"
)
DEFAULT_EXCLUSION_EDIT_URL = (
    "https://docs.google.com/spreadsheets/d/1-d9yoAdZJAD64XZOIPy2vMc314s9jsUGVwZV5uqnx1E/edit?usp=sharing"
)

EXCLUSION_CATEGORY_KEYS: tuple[str, ...] = (
    "proceedings_article",
    "book",
    "dataset",
    "thesis",
    "patent",
    "preprint",
    "report_other",
)

DEFAULT_EXCLUSION_CATEGORIES: dict[str, bool] = {
    key: True for key in EXCLUSION_CATEGORY_KEYS
}


def normalize_exclusion_categories(raw: dict | None) -> dict[str, bool]:
    """Normalize and migrate exclusion category toggles to the current schema.

    Migrates legacy v1 keys:
      - ``conference`` → ``proceedings_article``
      - ``book_chapter`` → ``book`` (only when ``book`` is not explicitly set)
    Drops unknown keys and fills any missing new categories (e.g. ``dataset``)
    from ``DEFAULT_EXCLUSION_CATEGORIES``.
    """
    result = dict(DEFAULT_EXCLUSION_CATEGORIES)
    if not isinstance(raw, dict):
        return result
    if "proceedings_article" not in raw and "conference" in raw:
        result["proceedings_article"] = bool(raw["conference"])
    if "book" not in raw and "book_chapter" in raw:
        result["book"] = bool(raw["book_chapter"])
    for key in EXCLUSION_CATEGORY_KEYS:
        if key in raw:
            result[key] = bool(raw[key])
    return result


class DatabaseConfig(BaseModel):
    id: str
    name: str
    enabled: bool = True


class AppSettings(BaseModel):
    # Folder that Parsing-page exports and Verification-page reports are
    # written to. Blank means "prompt me each time" via the renderer's
    # native file-save dialog.
    exported_pdf_dir: str = ""
    # The desktop host fetches this URL on startup and caches it locally for
    # offline use. In ML mode it supplies centrally synced non-DOI URL domain
    # allowlist entries (e.g. nature.com) and serves as the transitional
    # fallback if the ML classifier model isn't ready yet.
    exclusion_list_url: str = DEFAULT_EXCLUSION_LIST_URL
    exclusion_edit_url: str = DEFAULT_EXCLUSION_EDIT_URL
    # Master toggle for automatic source exclusion (both ML and Sheet modes).
    # When False, automatic exclusion rules are bypassed; manual per-card
    # user overrides on the Verification page still apply.
    exclusion_enabled: bool = True
    # Transitional exclusion engine selector: "ml" uses the lightweight ONNX
    # citation-type classifier (auto-falling back to "sheet" when unavailable);
    # "sheet" forces the legacy Google Sheets keyword/directive list.
    exclusion_mode: Literal["ml", "sheet"] = "ml"
    # Per-category auto-exclusion toggles used in ML mode.
    exclusion_categories: dict[str, bool] = Field(
        default_factory=lambda: dict(DEFAULT_EXCLUSION_CATEGORIES)
    )
    # Minimum calibrated probability required before ML auto-excludes a source.
    exclusion_confidence_threshold: float = 0.70
    # Deterministic year-cutoff rule (ML mode; Sheet mode uses @year-before).
    exclusion_year_before_enabled: bool = True
    exclusion_year_before: int = 2001
    # Deterministic non-DOI URL rule (ML mode; exceptions still come from the
    # centrally synced Google Sheet's bare-domain allowlist entries).
    exclusion_non_doi_url_enabled: bool = True
    databases: list[DatabaseConfig] = []
    api_keys: dict[str, str] = {}
    # Contact email advertised to Crossref / arXiv / OpenAlex polite pools.
    # Blank = stay in the anonymous public pool (stricter rate limits).
    polite_pool_email: str = ""
    # ISO-8601 date (UTC) when the user's OpenAIRE refresh token in
    # `api_keys["openaire"]` was last written. Refresh tokens expire 1 month
    # after issuance, so the UI uses this to warn the user before it dies.
    openaire_token_saved_at: str = ""
    # Persisted only — read by the renderer (i18n.changeLanguage). The backend
    # never consults this; all backend logs/messages are English.
    language: str = "tr"
    search_timeout: int = app_config.search_timeout
    max_concurrent_apis: int = app_config.max_concurrent_apis
    max_concurrent_sources_per_pdf: int = app_config.max_concurrent_sources_per_pdf
    # Persisted only — frontend-driven. The renderer decides whether to
    # auto-open Scholar after a verification finishes; backend has no knob.
    auto_scholar_after_verify: bool = True
    # When True, the verification orchestrator cancels still-pending Tier 1
    # verifiers as soon as one of them returns a saturated composite score
    # (>= 1.0) that classifies as "valid" (matching title, authors, and venue).
    # Off → every enabled DB is always queried, even when an early result
    # already proves the citation.
    strong_match_enabled: bool = True
    # When True, the verification orchestrator automatically orders enabled
    # databases based on configured API keys, polite-pool email, rate limits,
    # and per-source signals (DOI / arXiv ID) rather than the static manual
    # list order. Turning it off honours the user's drag-and-drop order.
    auto_database_order: bool = True
    # Persisted only — frontend-driven. The renderer decides whether to render
    # the "Bibliographic details" block in best-match cards on the verification
    # report PDF.
    report_include_bibliographic: bool = True
    # Callout text used by the Parsing page's per-decision-tag auto-annotate
    # buttons. Persisted so a user's edits survive app restarts.
    auto_callout_text_fabricated: str = "Literatürde bulunmamaktadır."
    auto_callout_text_citation: str = (
        "Künye bilgilerinde eksik/hatalı bilgiler bulunmaktadır."
    )

    @classmethod
    def default(cls) -> "AppSettings":
        return cls(
            exclusion_list_url=DEFAULT_EXCLUSION_LIST_URL,
            exclusion_edit_url=DEFAULT_EXCLUSION_EDIT_URL,
            databases=[
                DatabaseConfig(id="crossref", name="Crossref"),
                DatabaseConfig(id="openalex", name="OpenAlex"),
                DatabaseConfig(id="openaire", name="OpenAIRE"),
                DatabaseConfig(id="europe_pmc", name="Europe PMC"),
                DatabaseConfig(id="arxiv", name="arXiv"),
                DatabaseConfig(id="pubmed", name="PubMed"),
                DatabaseConfig(id="semantic_scholar", name="Semantic Scholar"),
                DatabaseConfig(id="trdizin", name="TRDizin"),
                DatabaseConfig(id="open_library", name="Open Library"),
                # BASE requires IP allowlist via base-search.net/about/en/contact.php
                # ("Access BASE's HTTP API"), so it's off by default. Users opt in
                # from Settings once they have allowlist access.
                DatabaseConfig(id="base", name="BASE", enabled=False),
                # Web of Science requires a Clarivate API key (Starter free token
                # or Expanded institutional key from developer.clarivate.com), so
                # off by default — same opt-in pattern as BASE.
                DatabaseConfig(id="wos", name="Web of Science", enabled=False),
            ],
            search_timeout=app_config.search_timeout,
            max_concurrent_apis=app_config.max_concurrent_apis,
            max_concurrent_sources_per_pdf=app_config.max_concurrent_sources_per_pdf,
        )
