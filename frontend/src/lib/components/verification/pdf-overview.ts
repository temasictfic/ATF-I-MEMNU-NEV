// Per-PDF summary of the verification store for the PDF list (left panel),
// the export buttons and the running-state checks.
//
// VerificationPage used to subscribe to the whole `resultsByPdf` map, so
// every WebSocket event (sources × databases per run) re-rendered the page,
// even for a PDF that wasn't on screen. `selectPdfOverview` returns one
// entry per PDF and keeps each entry's identity until one of its values
// changes. With `useShallow` the page then re-renders when a count or a
// running flag changes, not on every event.

import type { SourceRectangle, VerificationResult } from '../../api/types'
import type { ExclusionEntry } from '../../utils/exclusion-list'
import { sanitizeSourceText } from '../../utils/source-text'
import {
  computeExclusion,
  normalizeExclusionCacheKey,
  type ExclusionConfig,
  type MlExclusionPrediction,
} from '../../verification/exclusion'
import { effectiveDecisionTag } from '../../verification/tagState'

export interface PdfOverview {
  /** At least one non-excluded source of the PDF is `in_progress`. */
  running: boolean
  /** The PDF has any verification result on a non-excluded source. */
  hasResults: boolean
  // Display counts. For sources that are `in_progress`, the pre-rerun
  // snapshot (priorResultsByPdf) is counted if there is one, so the pills
  // update smoothly during a re-verify of an already (partly) verified PDF:
  // each completing source replaces its snapshot's contribution with its
  // new result, instead of dragging the totals to zero on optimistic
  // in_progress and climbing back up. First-time verifies (no snapshot)
  // count settled sources only.
  high: number
  medium: number
  low: number
  valid: number
  citation: number
  fabricated: number
}

/** Whether a PDF has at least one non-excluded source with a settled decision
 *  (Valid, Citation, or Fabricated). Used to decide whether the
 *  Citation/Fabricated card filter is meaningful for the PDF. */
export function hasSettledDecisions(overview: PdfOverview | undefined): boolean {
  if (!overview) return false
  return (overview.valid + overview.citation + overview.fabricated) > 0
}

type ResultMap = Record<string, VerificationResult>
type SourceLike = Pick<SourceRectangle, 'id' | 'text'>

const EMPTY_REASONS = {
  userDisabled: '',
  nonDoiUrl: '',
  yearBefore: '',
}

const EMPTY_EXCLUSIONS: ExclusionEntry[] = []
const EMPTY_TEXTS: Record<string, string> = {}
const EMPTY_ENABLED: Record<string, boolean> = {}
const EMPTY_ML_PREDICTIONS: Record<string, MlExclusionPrediction> = {}

interface CacheEntry {
  results: ResultMap
  prior: ResultMap | undefined
  sources: readonly SourceLike[] | undefined
  verifyTexts: Record<string, string>
  enabledSources: Record<string, boolean>
  exclusionEntries: readonly ExclusionEntry[]
  exclusionConfig: ExclusionConfig | undefined
  mlPredictions: Record<string, MlExclusionPrediction>
  excludedIds: Set<string> | null
  overview: PdfOverview
}

const cache = new Map<string, CacheEntry>()

function computeExcludedIds(
  sources: readonly SourceLike[],
  verifyTexts: Record<string, string>,
  enabledSources: Record<string, boolean>,
  exclusionEntries: ExclusionEntry[],
  exclusionConfig: ExclusionConfig | undefined,
  mlPredictions: Record<string, MlExclusionPrediction>,
): Set<string> {
  const excluded = new Set<string>()
  for (const source of sources) {
    const text = verifyTexts[source.id] ?? sanitizeSourceText(source.text ?? '')
    const pred = mlPredictions[normalizeExclusionCacheKey(text)]
    if (
      computeExclusion(
        text,
        enabledSources[source.id],
        exclusionEntries,
        EMPTY_REASONS,
        exclusionConfig,
        pred,
      ).excluded
    ) {
      excluded.add(source.id)
    }
  }
  return excluded
}

function computeOverview(
  pdfResults: ResultMap,
  priorMap: ResultMap,
  sources: readonly SourceLike[] | undefined,
  verifyTexts: Record<string, string>,
  enabledSources: Record<string, boolean>,
  exclusionEntries: ExclusionEntry[],
  exclusionConfig: ExclusionConfig | undefined,
  mlPredictions: Record<string, MlExclusionPrediction>,
  excludedIds: Set<string> | null,
): PdfOverview {
  let high = 0, medium = 0, low = 0
  let valid = 0, citation = 0, fabricated = 0
  let running = false
  let hasResults = false

  const tally = (sourceId: string, r: VerificationResult) => {
    hasResults = true
    if (r.status === 'in_progress') running = true
    // Pick the "effective" result: settled current result wins,
    // otherwise the pre-rerun snapshot, otherwise nothing.
    let eff: VerificationResult | undefined
    if (r.status === 'high' || r.status === 'medium' || r.status === 'low') {
      eff = r
    } else if (r.status === 'in_progress' && priorMap[sourceId]) {
      eff = priorMap[sourceId]
    }
    if (!eff) return
    if (eff.status === 'high') high++
    else if (eff.status === 'medium') medium++
    else if (eff.status === 'low') low++
    // Skip cancelled-with-no-data rows so the Fabricated pill doesn't
    // inflate to the full ref count after a Stop on a partially-completed
    // run. Older cache files can still carry these; a cancel now deletes
    // the entry, so this guard stays only for that data.
    if (
      eff.status === 'low'
      && !eff.best_match
      && (eff.databases_searched?.length ?? 0) === 0
    ) return
    const tag = effectiveDecisionTag(eff)
    if (tag === 'valid') valid++
    else if (tag === 'citation') citation++
    else if (tag === 'fabricated') fabricated++
  }

  if (sources !== undefined) {
    // Match buildVerificationReportForPdf: count only current, non-Excluded
    // sources so the left-panel pills always agree with the exported report
    // and never include stale cache IDs or excluded cards.
    for (const source of sources) {
      const r = pdfResults[source.id]
      if (!r) continue
      if (excludedIds?.has(source.id)) continue
      tally(source.id, r)
    }
  } else {
    for (const [sourceId, r] of Object.entries(pdfResults)) {
      const override = enabledSources[sourceId]
      const text = verifyTexts[sourceId]
      const pred = text !== undefined ? mlPredictions[normalizeExclusionCacheKey(text)] : undefined
      if (
        override === false
        || (
          text !== undefined
          && computeExclusion(
            text,
            override,
            exclusionEntries,
            EMPTY_REASONS,
            exclusionConfig,
            pred,
          ).excluded
        )
      ) {
        continue
      }
      tally(sourceId, r)
    }
  }

  return { running, hasResults, high, medium, low, valid, citation, fabricated }
}

function sameOverview(a: PdfOverview, b: PdfOverview): boolean {
  return a.running === b.running
    && a.hasResults === b.hasResults
    && a.high === b.high
    && a.medium === b.medium
    && a.low === b.low
    && a.valid === b.valid
    && a.citation === b.citation
    && a.fabricated === b.fabricated
}

const EMPTY: ResultMap = {}

export function selectPdfOverview(
  state: {
    resultsByPdf: Record<string, ResultMap>
    priorResultsByPdf: Record<string, ResultMap>
    verifyTexts?: Record<string, string>
    enabledSources?: Record<string, boolean>
  },
  sourcesByPdf?: Record<string, readonly SourceLike[]>,
  exclusionEntries: ExclusionEntry[] = EMPTY_EXCLUSIONS,
  exclusionConfig?: ExclusionConfig,
  mlPredictions: Record<string, MlExclusionPrediction> = EMPTY_ML_PREDICTIONS,
): Record<string, PdfOverview> {
  const verifyTexts = state.verifyTexts ?? EMPTY_TEXTS
  const enabledSources = state.enabledSources ?? EMPTY_ENABLED
  const out: Record<string, PdfOverview> = {}
  for (const [pdfId, results] of Object.entries(state.resultsByPdf)) {
    const prior = state.priorResultsByPdf[pdfId]
    const sources = sourcesByPdf?.[pdfId]
    const cached = cache.get(pdfId)
    if (
      cached
      && cached.results === results
      && cached.prior === prior
      && cached.sources === sources
      && cached.verifyTexts === verifyTexts
      && cached.enabledSources === enabledSources
      && cached.exclusionEntries === exclusionEntries
      && cached.exclusionConfig === exclusionConfig
      && cached.mlPredictions === mlPredictions
    ) {
      out[pdfId] = cached.overview
      continue
    }
    // Reuse cached per-PDF exclusion set whenever only results/prior changed
    // (e.g. on every verify_db_checked / verify_source_done tick).
    const excludedIds = sources === undefined
      ? null
      : (
          cached
          && cached.excludedIds !== null
          && cached.sources === sources
          && cached.verifyTexts === verifyTexts
          && cached.enabledSources === enabledSources
          && cached.exclusionEntries === exclusionEntries
          && cached.exclusionConfig === exclusionConfig
          && cached.mlPredictions === mlPredictions
        )
          ? cached.excludedIds
          : computeExcludedIds(
              sources,
              verifyTexts,
              enabledSources,
              exclusionEntries,
              exclusionConfig,
              mlPredictions,
            )

    const next = computeOverview(
      results ?? EMPTY,
      prior ?? EMPTY,
      sources,
      verifyTexts,
      enabledSources,
      exclusionEntries,
      exclusionConfig,
      mlPredictions,
      excludedIds,
    )
    const overview = cached && sameOverview(cached.overview, next) ? cached.overview : next
    cache.set(pdfId, {
      results,
      prior,
      sources,
      verifyTexts,
      enabledSources,
      exclusionEntries,
      exclusionConfig,
      mlPredictions,
      excludedIds,
      overview,
    })
    out[pdfId] = overview
  }
  for (const key of cache.keys()) {
    if (!(key in state.resultsByPdf)) {
      cache.delete(key)
    }
  }
  return out
}
