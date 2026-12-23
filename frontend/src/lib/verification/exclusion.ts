import { foldExclusionText, type ExclusionEntry } from '../utils/exclusion-list'

export type ExclusionCategory =
  | 'journal_article'
  | 'proceedings_article'
  | 'book'
  | 'dataset'
  | 'thesis'
  | 'patent'
  | 'preprint'
  | 'report_other'

export type ExcludableCategory = Exclude<ExclusionCategory, 'journal_article'>

export const EXCLUDABLE_CATEGORIES: readonly ExcludableCategory[] = [
  'proceedings_article',
  'book',
  'dataset',
  'thesis',
  'patent',
  'preprint',
  'report_other',
]

export const DEFAULT_EXCLUSION_CATEGORIES: Record<ExcludableCategory, boolean> = {
  proceedings_article: true,
  book: true,
  dataset: true,
  thesis: true,
  patent: true,
  preprint: true,
  report_other: true,
}

export interface MlExclusionPrediction {
  category: ExclusionCategory
  confidence: number
}

export interface ExclusionConfig {
  enabled: boolean
  mode: 'ml' | 'sheet'
  mlReady: boolean
  categories: Record<ExcludableCategory, boolean>
  confidenceThreshold: number
  yearBeforeEnabled: boolean
  yearBefore: number
  nonDoiUrlEnabled: boolean
}

export type ExclusionInfo =
  | {
      excluded: true
      reason: string
      kind: 'user' | 'ml' | 'word' | 'non-doi-url' | 'year-before'
      category?: ExclusionCategory
      confidence?: number
    }
  | {
      excluded: false
      category?: ExclusionCategory
      confidence?: number
    }

const URL_RE = /(?:https?:\/\/|www\.)[^\s<>()]+/gi
const DOI_RE = /\b10\.\d{4,9}\/\S+/gi
const YEAR_RE = /(?:19|20)\d{2}/
const YEAR_PATTERNS: readonly RegExp[] = [
  /\((?:[A-Za-zÀ-ɏ]+\.?\s+)?((?:19|20)\d{2})[a-z]?\s*(?:[,)]|$)/i,
  /\b((?:19|20)\d{2})[a-z]?\s*;\s*\d{1,4}(?:\s*\(|\s*:|\b)/,
  /(?:^|[.,]\s*)((?:19|20)\d{2})[a-z]?(?=\s*(?:[,.;)]|$))/,
  // IEEE-style: ", May 1997." — month name (abbreviated or full) before year
  /(?:^|[.,]\s*)(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s*\.?\s*((?:19|20)\d{2})[a-z]?(?=\s*(?:[,.;)]|$))/i,
]

interface ParsedExclusionEntries {
  nonDoiUrlEntry: ExclusionEntry | null
  yearBeforeEntry: ExclusionEntry | null
  allowedDomains: string[]
  wordEntries: ExclusionEntry[]
}

const _parsedEntriesCache = new WeakMap<readonly ExclusionEntry[], ParsedExclusionEntries>()

function getParsedEntries(exclusionEntries: readonly ExclusionEntry[]): ParsedExclusionEntries {
  let cached = _parsedEntriesCache.get(exclusionEntries)
  if (cached) return cached
  let nonDoiUrlEntry: ExclusionEntry | null = null
  let yearBeforeEntry: ExclusionEntry | null = null
  const allowedDomains: string[] = []
  const wordEntries: ExclusionEntry[] = []
  for (const entry of exclusionEntries) {
    if (entry.kind === 'non-doi-url') {
      nonDoiUrlEntry = entry
    } else if (entry.kind === 'non-doi-domain') {
      if (entry.domain) allowedDomains.push(entry.domain)
    } else if (entry.kind === 'year-before') {
      yearBeforeEntry ??= entry
    } else if (entry.word) {
      wordEntries.push(entry)
    }
  }
  cached = { nonDoiUrlEntry, yearBeforeEntry, allowedDomains, wordEntries }
  _parsedEntriesCache.set(exclusionEntries, cached)
  return cached
}

export function normalizeExclusionCacheKey(text: string): string {
  return (text || '').trim().replace(/\s+/g, ' ')
}

export function buildExclusionConfig(
  settings: {
    exclusion_enabled?: boolean
    exclusion_mode?: 'ml' | 'sheet'
    exclusion_categories?: Partial<Record<ExcludableCategory, boolean>> & Record<string, boolean | undefined>
    exclusion_confidence_threshold?: number
    exclusion_year_before_enabled?: boolean
    exclusion_year_before?: number
    exclusion_non_doi_url_enabled?: boolean
  } | undefined,
  mlReady: boolean,
): ExclusionConfig {
  const rawCats = settings?.exclusion_categories ?? {}
  const categories: Record<ExcludableCategory, boolean> = { ...DEFAULT_EXCLUSION_CATEGORIES }
  if (rawCats.proceedings_article === undefined && typeof rawCats.conference === 'boolean') {
    categories.proceedings_article = rawCats.conference
  }
  if (rawCats.book === undefined && typeof rawCats.book_chapter === 'boolean') {
    categories.book = rawCats.book_chapter
  }
  for (const key of EXCLUDABLE_CATEGORIES) {
    if (typeof rawCats[key] === 'boolean') {
      categories[key] = rawCats[key]
    }
  }
  return {
    enabled: settings?.exclusion_enabled ?? true,
    mode: settings?.exclusion_mode === 'sheet' ? 'sheet' : 'ml',
    mlReady,
    categories,
    confidenceThreshold: settings?.exclusion_confidence_threshold ?? 0.70,
    yearBeforeEnabled: settings?.exclusion_year_before_enabled ?? true,
    yearBefore: settings?.exclusion_year_before ?? 2001,
    nonDoiUrlEnabled: settings?.exclusion_non_doi_url_enabled ?? true,
  }
}

/**
 * Find a publication-year-shaped value without invoking the citation NER
 * service. We intentionally accept only conventional bibliography positions
 * (parenthesized, Vancouver `YYYY;volume`, or punctuation-delimited years),
 * and mask URLs/DOIs first so identifier digits cannot become a year.
 */
export function extractCitationYear(sourceText: string): number | undefined {
  const masked = sourceText
    .replace(URL_RE, match => ' '.repeat(match.length))
    .replace(DOI_RE, match => ' '.repeat(match.length))
  for (const pattern of YEAR_PATTERNS) {
    const match = masked.match(pattern)
    if (!match) continue
    const year = Number(match[1])
    if (YEAR_RE.test(match[1]) && year >= 1900 && year <= 2099) return year
  }
  return undefined
}

export interface ExclusionReasons {
  userDisabled: string
  nonDoiUrl: string
  yearBefore: string
  yearBeforeWithYear?: (year: number) => string
  categories?: Partial<Record<ExcludableCategory, string>>
}

function urlHostname(rawUrl: string): string | null {
  try {
    // Citation punctuation often immediately follows a URL.
    let cleaned = rawUrl.replace(/[.,;:)}\]"']+$/, '')
    // Handle URLs without a protocol prefix (e.g. www.example.org).
    if (!/^https?:\/\//i.test(cleaned)) {
      cleaned = 'https://' + cleaned
    }
    return new URL(cleaned).hostname.toLowerCase()
  } catch {
    return null
  }
}

function isDoiHostname(hostname: string | null): boolean {
  return hostname === 'doi.org' || hostname === 'dx.doi.org' || hostname === 'www.doi.org'
}

function isAllowedHostname(hostname: string | null, allowedDomains: string[]): boolean {
  return hostname !== null && allowedDomains.some(domain => hostname === domain || hostname.endsWith(`.${domain}`))
}

function hasDisallowedNonDoiUrl(sourceText: string, allowedDomains: string[]): boolean {
  const urls = sourceText.match(URL_RE)
  if (!urls) return false
  for (const url of urls) {
    const host = urlHostname(url)
    if (isDoiHostname(host)) continue
    if (!isAllowedHostname(host, allowedDomains)) return true
  }
  return false
}

/**
 * Decide whether a card is Muaf (excluded from verification) and why.
 *
 * `override` is the renderer's `enabledSources[id]` value, raw — pass
 * `undefined` for "no user choice yet", `true` for explicit force-enable,
 * `false` for explicit user-disable.
 *
 * Priority (first match wins):
 *   1. `override === true` → user override beats every other rule. Not Muaf.
 *   2. Active automatic rules:
 *      - **Hybrid ML mode** (`config.mode === 'ml' && config.mlReady`):
 *        a. Deterministic year cutoff (`config.yearBeforeEnabled && year < config.yearBefore`)
 *        b. Deterministic non-DOI URL (`config.nonDoiUrlEnabled`) using the
 *           centrally synced `non-doi-domain` allowlist entries from `exclusionEntries`
 *        c. ML reference-type prediction (`category !== 'journal_article'`,
 *           category enabled in `config.categories`, `confidence >= config.confidenceThreshold`)
 *      - **Legacy Sheet mode / Transitional fallback** (`!config || config.mode === 'sheet' || !config.mlReady`):
 *        a. Word from the exclusion file appears in the text → file's reason
 *        b. `@year-before` directive in exclusion file
 *        c. `@non-doi-url` directive in exclusion file + bare-domain allowlist
 *   3. `override === false` → "User excluded it".
 *   4. Otherwise → not Muaf.
 */
export function computeExclusion(
  sourceText: string,
  override: boolean | undefined,
  exclusionEntries: ExclusionEntry[],
  reasons: ExclusionReasons,
  config?: ExclusionConfig,
  mlPrediction?: MlExclusionPrediction,
): ExclusionInfo {
  const mlMeta = mlPrediction
    ? { category: mlPrediction.category, confidence: mlPrediction.confidence }
    : {}

  if (override === true) return { excluded: false, ...mlMeta }

  if (config?.enabled === false) {
    if (override === false) {
      return { excluded: true, reason: reasons.userDisabled, kind: 'user', ...mlMeta }
    }
    return { excluded: false, ...mlMeta }
  }

  const useMl = config?.mode === 'ml' && config.mlReady === true

  // Memoized per `exclusionEntries` reference so hot loops (selectPdfOverview,
  // sourceCards) avoid rescanning entries and reallocating `allowedDomains`.
  const { nonDoiUrlEntry, yearBeforeEntry, allowedDomains, wordEntries } =
    getParsedEntries(exclusionEntries)

  if (useMl && config) {
    if (config.yearBeforeEnabled) {
      const citationYear = extractCitationYear(sourceText)
      if (citationYear !== undefined && citationYear < config.yearBefore) {
        const yearReason = reasons.yearBeforeWithYear
          ? reasons.yearBeforeWithYear(config.yearBefore)
          : reasons.yearBefore
        return {
          excluded: true,
          reason: yearReason,
          kind: 'year-before',
          ...mlMeta,
        }
      }
    }

    if (config.nonDoiUrlEnabled && hasDisallowedNonDoiUrl(sourceText, allowedDomains)) {
      return {
        excluded: true,
        reason: reasons.nonDoiUrl,
        kind: 'non-doi-url',
        ...mlMeta,
      }
    }

    if (
      mlPrediction
      && mlPrediction.category !== 'journal_article'
      && config.categories[mlPrediction.category] !== false
      && mlPrediction.confidence >= config.confidenceThreshold
    ) {
      const catReason = reasons.categories?.[mlPrediction.category] || mlPrediction.category
      return {
        excluded: true,
        reason: catReason,
        kind: 'ml',
        category: mlPrediction.category,
        confidence: mlPrediction.confidence,
      }
    }
  } else {
    // Legacy Google Sheet mode (or automatic transitional fallback when ML isn't ready)
    if (wordEntries.length > 0) {
      const lower = foldExclusionText(sourceText)
      for (const entry of wordEntries) {
        if (entry.word && lower.includes(entry.word)) {
          return { excluded: true, reason: entry.reason || entry.word, kind: 'word', ...mlMeta }
        }
      }
    }

    if (yearBeforeEntry?.yearBefore !== undefined) {
      const citationYear = extractCitationYear(sourceText)
      if (citationYear !== undefined && citationYear < yearBeforeEntry.yearBefore) {
        return {
          excluded: true,
          reason: yearBeforeEntry.reason || reasons.yearBefore,
          kind: 'year-before',
          ...mlMeta,
        }
      }
    }

    if (nonDoiUrlEntry !== null && hasDisallowedNonDoiUrl(sourceText, allowedDomains)) {
      return {
        excluded: true,
        reason: nonDoiUrlEntry.reason || reasons.nonDoiUrl,
        kind: 'non-doi-url',
        ...mlMeta,
      }
    }
  }

  if (override === false) {
    return { excluded: true, reason: reasons.userDisabled, kind: 'user', ...mlMeta }
  }
  return { excluded: false, ...mlMeta }
}

export type BulkEnableAction = 'disableAll' | 'clearOverrides' | 'enableAll'
export type BulkEnableLabel = 'disableAll' | 'enableNonMuaf' | 'enableAll'

export interface BulkEnableTransition {
  action: BulkEnableAction
  label: BulkEnableLabel
}

/**
 * Compute the next store action and accessible label for the verification
 * toolbar's 3-state bulk enable button (`enabledCount / totalCount`).
 *
 * Normal cycle when some (but not all) sources are auto-excluded (`0 < nonMuafCount < totalCount`):
 *   all enabled -> disableAll (0) -> clearOverrides (nonMuafCount) -> enableAll (all)
 *
 * Degenerate 2-state cases:
 *   - All sources auto-excluded (`nonMuafCount === 0`): clearing overrides from 0
 *     would leave 0 sources enabled (a no-op), so jump directly to `enableAll`.
 *   - No sources auto-excluded (`nonMuafCount >= totalCount`): clearing overrides
 *     from 0 already enables every source without stamping sticky `true` overrides,
 *     and is labeled `enableAll`.
 */
export function getBulkEnableTransition(
  enabledCount: number,
  totalCount: number,
  nonMuafCount: number,
): BulkEnableTransition {
  if (totalCount > 0 && enabledCount >= totalCount) {
    return { action: 'disableAll', label: 'disableAll' }
  }
  if (enabledCount === 0 && nonMuafCount > 0) {
    return {
      action: 'clearOverrides',
      label: nonMuafCount >= totalCount ? 'enableAll' : 'enableNonMuaf',
    }
  }
  return { action: 'enableAll', label: 'enableAll' }
}
