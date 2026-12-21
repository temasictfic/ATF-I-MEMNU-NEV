import { create } from 'zustand'
import type { DecisionTag, ScholarCandidate } from '../api/types'
import type {
  ScholarQueueItem,
  ScholarScanPhase,
  ScholarScanStatus,
} from '../services/scholar-scanner'
import { scholarScanner } from '../services/scholar-scanner'
import { extractQueryFromScholarUrl } from '../services/scholar-helpers'
import { useVerificationStore } from './verification-store'
import { useSourcesStore } from './sources-store'
import { useSettingsStore } from './settings-store'
import { sanitizeSourceText, sanitizeSourceTextForSearch } from '../utils/source-text'
import {
  buildExclusionConfig,
  computeExclusion,
  normalizeExclusionCacheKey,
} from '../verification/exclusion'
import { getMuafReasons } from '../verification/muaf-reasons'
import { effectiveDecisionTag, shouldAutoScholarScan } from '../verification/tagState'
import { api } from '../api/rest-client'

export interface PendingScholarScan {
  id: string
  pdfId: string
  sourceIds?: string[]
}

export interface ScholarRecentResult {
  pdfId: string
  sourceId: string
  decision: DecisionTag
  previousDecision: DecisionTag | null
  upgraded: boolean
  bestMatchChanged: boolean
  candidatesCount: number
  fromCache: boolean
}

export interface ScholarResultCounts {
  valid: number
  citation: number
  fabricated: number
  upgraded: number
}

const EMPTY_COUNTS: ScholarResultCounts = {
  valid: 0,
  citation: 0,
  fabricated: 0,
  upgraded: 0,
}

const MAX_RECENT_RESULTS = 15

const DECISION_RANK: Record<DecisionTag, number> = {
  fabricated: 0,
  citation: 1,
  valid: 2,
}

interface ScholarScanState {
  status: ScholarScanStatus
  phase: ScholarScanPhase
  queue: ScholarQueueItem[]
  pendingScans: PendingScholarScan[]
  activePdfId: string | null
  activeSourceIds: string[] | null
  activeSourceId: string | null
  currentIndex: number
  totalInQueue: number
  foundCount: number
  resultCounts: ScholarResultCounts
  recentResults: ScholarRecentResult[]
  captchaUrl: string | null
  currentSourceId: string | null
  lastDoneSourceId: string | null
  lastDoneUpdated: boolean | null
  completedPdfId: string | null
  completionSequence: number
  closeOverlayFn: (() => void) | null

  startScanForPdf: (pdfId: string) => Promise<void>
  startScanForSource: (pdfId: string, sourceId: string) => Promise<void>
  removePendingScan: (id: string) => void
  clearPendingScans: () => void
  skipCurrentScan: () => void
  cancelScan: () => void
  resumeAfterCaptcha: (preExtractedCandidates?: ScholarCandidate[]) => void
  setCloseOverlayFn: (fn: (() => void) | null) => void
}

export const useScholarScanStore = create<ScholarScanState>((set, get) => {
  let pendingScanSeq = 0
  let preparingScan = false
  let scanGeneration = 0
  let activeScanPdfId: string | null = null
  let activeScanSourceIds: string[] | null = null

  function isSourceExcludedLive(pdfId: string, sourceId: string): boolean {
    const src = (useSourcesStore.getState().sourcesByPdf[pdfId] ?? []).find(s => s.id === sourceId)
    if (!src) return true
    const verStore = useVerificationStore.getState()
    const settingsState = useSettingsStore.getState()
    const text = verStore.verifyTexts[sourceId] ?? sanitizeSourceText(src.text)
    const exclusionConfig = buildExclusionConfig(settingsState.settings, settingsState.mlExclusionReady)
    const pred = settingsState.mlPredictions[normalizeExclusionCacheKey(text)]
    return computeExclusion(
      text,
      verStore.enabledSources[sourceId],
      settingsState.exclusionEntries,
      getMuafReasons(),
      exclusionConfig,
      pred,
    ).excluded
  }

  // Wire up scanner callbacks
  scholarScanner.setCallbacks({
    onStatusChange: (status) => {
      if (status === 'done' && activeScanPdfId) {
        const completedPdfId = activeScanPdfId
        activeScanPdfId = null
        activeScanSourceIds = null
        set(state => ({
          status,
          phase: 'idle',
          activePdfId: null,
          activeSourceIds: null,
          activeSourceId: null,
          completedPdfId,
          completionSequence: state.completionSequence + 1,
        }))
        // Verify All can finish another PDF while the current Scholar scan is
        // still running. Start its queued scan only after the scanner is free.
        queueMicrotask(() => void runNextScan())
        return
      }
      if (status === 'cancelled' || status === 'idle') {
        set({ status, phase: 'idle', activeSourceId: null })
        return
      }
      set({ status })
    },
    onPhaseChange: (phase, sourceId) => {
      set({ phase, activeSourceId: sourceId })
    },
    onProgress: (current, total, foundCount) =>
      set({ currentIndex: current, totalInQueue: total, foundCount }),
    onCaptcha: (url) => set({ captchaUrl: url, phase: 'captcha' }),
    onCaptchaResolved: () => {
      const closeFn = useScholarScanStore.getState().closeOverlayFn
      if (closeFn) closeFn()
      set({ captchaUrl: null })
    },
    onError: (_sourceId, _error) => {
      // Errors are non-fatal; scanner continues to next item
    },
    shouldSkipItem: (item) => {
      if (isSourceExcludedLive(item.pdfId, item.sourceId)) return true
      // For automatic PDF scans, skip sources that already became Valid
      // (e.g., via manual override or re-verify while waiting in queue).
      if (activeScanSourceIds === null) {
        const result = useVerificationStore.getState().resultsByPdf[item.pdfId]?.[item.sourceId]
        if (!shouldAutoScholarScan(result)) return true
      }
      return false
    },
    onSourceDone: (event) => {
      const {
        pdfId,
        sourceId,
        updated,
        bestMatchChanged,
        candidatesCount,
        decisionTag,
        previousDecisionTag,
        fromCache,
        skipped,
      } = event
      if (skipped) return

      const liveResult = useVerificationStore.getState().resultsByPdf[pdfId]?.[sourceId]
      const decision: DecisionTag = decisionTag ?? effectiveDecisionTag(liveResult)
      const previousDecision = previousDecisionTag ?? null
      const upgraded =
        previousDecision !== null &&
        DECISION_RANK[decision] > DECISION_RANK[previousDecision]

      const entry: ScholarRecentResult = {
        pdfId,
        sourceId,
        decision,
        previousDecision,
        upgraded,
        bestMatchChanged,
        candidatesCount,
        fromCache,
      }

      set((state) => ({
        currentSourceId: sourceId,
        lastDoneSourceId: sourceId,
        lastDoneUpdated: updated,
        resultCounts: {
          valid: state.resultCounts.valid + (decision === 'valid' ? 1 : 0),
          citation: state.resultCounts.citation + (decision === 'citation' ? 1 : 0),
          fabricated: state.resultCounts.fabricated + (decision === 'fabricated' ? 1 : 0),
          upgraded: state.resultCounts.upgraded + (upgraded ? 1 : 0),
        },
        recentResults: [entry, ...state.recentResults].slice(0, MAX_RECENT_RESULTS),
      }))

      // Locally mark "Google Scholar" as searched for this source so the
      // DATABASE RESULTS list updates immediately, independent of any WS
      // broadcast race. The backend's verify_source_done update is still the
      // source of truth for best_match / all_results.
      useVerificationStore.setState((state) => {
        const prev = state.resultsByPdf[pdfId]?.[sourceId]
        if (!prev || prev.databases_searched.includes('Google Scholar')) return state
        return {
          resultsByPdf: {
            ...state.resultsByPdf,
            [pdfId]: {
              ...state.resultsByPdf[pdfId],
              [sourceId]: {
                ...prev,
                databases_searched: [...prev.databases_searched, 'Google Scholar'],
              },
            },
          },
        }
      })
    },
  })

  // Build the scan queue. Reuses the backend's pre-extracted `scholar_url`
  // query for unedited sources so queue prep avoids redundant `/extract-fields`
  // round-trips; only falls back to NER extraction when edited or missing.
  const NER_EXTRACT_CONCURRENCY = 4

  async function buildQueue(
    pdfId: string,
    sourceIds?: string[],
    generation?: number,
  ): Promise<ScholarQueueItem[]> {
    const initialVerStore = useVerificationStore.getState()
    const srcStore = useSourcesStore.getState()
    const initialResults = initialVerStore.resultsByPdf[pdfId] ?? {}
    const sources = srcStore.sourcesByPdf[pdfId] ?? []

    // Pre-filter to candidate sources before classifying/evaluating exclusions
    // so single-source or targeted scans don't classify the entire PDF.
    const sourceIdSet = sourceIds ? new Set(sourceIds) : null
    const candidates = sources.filter(s => {
      if (sourceIdSet) return sourceIdSet.has(s.id)
      const res = initialResults[s.id]
      if (!shouldAutoScholarScan(res)) return false
      // Skip sources already searched on Google Scholar unless the user
      // edited the citation text since the original detection.
      const defaultClean = sanitizeSourceText(s.text)
      const currentText = initialVerStore.verifyTexts[s.id] ?? defaultClean
      const isEdited = currentText !== defaultClean
      if (!isEdited && res?.databases_searched?.includes('Google Scholar')) {
        return false
      }
      return true
    })
    if (candidates.length === 0) return []

    const textsToClassify = candidates
      .map(s => initialVerStore.verifyTexts[s.id] ?? sanitizeSourceText(s.text))
      .filter(Boolean)
    if (textsToClassify.length > 0) {
      await useSettingsStore.getState().classifyExclusionTexts(textsToClassify)
      if (generation !== undefined && generation !== scanGeneration) return []
    }

    const verStore = useVerificationStore.getState()
    const latestResults = verStore.resultsByPdf[pdfId] ?? initialResults
    const enabledSources = verStore.enabledSources
    const settingsState = useSettingsStore.getState()
    const exclusionEntries = settingsState.exclusionEntries
    const exclusionConfig = buildExclusionConfig(settingsState.settings, settingsState.mlExclusionReady)
    const mlPredictions = settingsState.mlPredictions
    const muafReasons = getMuafReasons()

    const selected = candidates.filter((s) => {
      // Drop Muaf cards regardless of which entry-point asked for the
      // scan. The single-source path used to short-circuit on the
      // explicit `sourceIds` argument and bypass every Muaf check —
      // which let a Muaf card slip through when a stale pendingRef
      // queued it from an earlier individual-verify click.
      const text = verStore.verifyTexts[s.id] ?? sanitizeSourceText(s.text)
      const pred = mlPredictions[normalizeExclusionCacheKey(text)]
      const info = computeExclusion(
        text,
        enabledSources[s.id],
        exclusionEntries,
        muafReasons,
        exclusionConfig,
        pred,
      )
      return !info.excluded
    })

    const items = new Array<ScholarQueueItem>(selected.length)
    const needsNerIndices: number[] = []

    // Fast path: populate unedited sources straight from `result.scholar_url`
    // (already NER-extracted during main verification).
    for (let i = 0; i < selected.length; i++) {
      const s = selected[i]
      const defaultClean = sanitizeSourceText(s.text)
      const rawText = verStore.verifyTexts[s.id] ?? defaultClean
      const isEdited = rawText !== defaultClean
      const preExtracted = !isEdited
        ? extractQueryFromScholarUrl(latestResults[s.id]?.scholar_url)
        : ''
      if (preExtracted) {
        items[i] = {
          pdfId,
          sourceId: s.id,
          searchText: sanitizeSourceTextForSearch(preExtracted),
          fullSourceText: rawText,
        }
      } else {
        needsNerIndices.push(i)
      }
    }

    if (needsNerIndices.length > 0) {
      let cursor = 0
      const workerCount = Math.min(NER_EXTRACT_CONCURRENCY, needsNerIndices.length)

      async function worker(): Promise<void> {
        while (true) {
          if (generation !== undefined && generation !== scanGeneration) return
          const pos = cursor++
          if (pos >= needsNerIndices.length) return
          const idx = needsNerIndices[pos]
          const s = selected[idx]
          const rawText = verStore.verifyTexts[s.id] ?? sanitizeSourceText(s.text)
          let searchText = ''
          try {
            const parsed = await api.extractFields(rawText, true)
            searchText = parsed?.title?.trim() ?? ''
          } catch (err) {
            console.warn(`[Scholar] extractFields failed for ${s.id}:`, err)
          }
          if (!searchText) {
            searchText = sanitizeSourceTextForSearch(rawText)
          } else {
            searchText = sanitizeSourceTextForSearch(searchText)
          }
          items[idx] = { pdfId, sourceId: s.id, searchText, fullSourceText: rawText }
        }
      }

      await Promise.all(Array.from({ length: workerCount }, () => worker()))
    }

    if (generation !== undefined && generation !== scanGeneration) return []
    return items
  }

  async function runNextScan(): Promise<void> {
    if (preparingScan) return
    const scannerStatus = scholarScanner.getStatus()
    if (scannerStatus === 'scanning' || scannerStatus === 'captcha') return

    const currentPending = get().pendingScans
    if (currentPending.length === 0) return

    const [request, ...restPending] = currentPending
    preparingScan = true
    activeScanPdfId = request.pdfId
    activeScanSourceIds = request.sourceIds ?? null
    const generation = scanGeneration
    set({
      status: 'scanning',
      phase: 'preparing',
      pendingScans: restPending,
      activePdfId: request.pdfId,
      activeSourceIds: request.sourceIds ?? null,
      activeSourceId: request.sourceIds?.[0] ?? null,
      queue: [],
      totalInQueue: 0,
      currentIndex: 0,
      foundCount: 0,
      resultCounts: { ...EMPTY_COUNTS },
      recentResults: [],
      captchaUrl: null,
      lastDoneSourceId: null,
      lastDoneUpdated: null,
    })

    let queue: ScholarQueueItem[] = []
    try {
      queue = await buildQueue(request.pdfId, request.sourceIds, generation)
    } catch (err) {
      console.error('[Scholar] Failed to build scan queue:', err)
      activeScanPdfId = null
      activeScanSourceIds = null
      set({
        status: 'idle',
        phase: 'idle',
        activePdfId: null,
        activeSourceIds: null,
        activeSourceId: null,
        captchaUrl: null,
      })
      queueMicrotask(() => void runNextScan())
      return
    } finally {
      preparingScan = false
    }
    if (generation !== scanGeneration) return

    if (queue.length === 0) {
      // An empty queue is still a completed Scholar pass for this PDF.
      activeScanPdfId = null
      activeScanSourceIds = null
      set(state => ({
        status: 'done',
        phase: 'idle',
        activePdfId: null,
        activeSourceIds: null,
        activeSourceId: null,
        completedPdfId: request.pdfId,
        completionSequence: state.completionSequence + 1,
      }))
      queueMicrotask(() => void runNextScan())
      return
    }

    set({ queue, totalInQueue: queue.length })
    await scholarScanner.startScan(queue)
  }

  function enqueueScan(request: { pdfId: string; sourceIds?: string[] }): void {
    const state = get()
    const key = JSON.stringify(request.sourceIds)
    const duplicate = state.pendingScans.some(
      pending => pending.pdfId === request.pdfId
        && JSON.stringify(pending.sourceIds) === key,
    )
    if (!duplicate) {
      const next: PendingScholarScan = {
        id: `scan-${++pendingScanSeq}`,
        pdfId: request.pdfId,
        sourceIds: request.sourceIds,
      }
      set({ pendingScans: [...state.pendingScans, next] })
    }
    void runNextScan()
  }

  return {
    status: 'idle',
    phase: 'idle',
    queue: [],
    pendingScans: [],
    activePdfId: null,
    activeSourceIds: null,
    activeSourceId: null,
    currentIndex: 0,
    totalInQueue: 0,
    foundCount: 0,
    resultCounts: { ...EMPTY_COUNTS },
    recentResults: [],
    captchaUrl: null,
    currentSourceId: null,
    lastDoneSourceId: null,
    lastDoneUpdated: null,
    completedPdfId: null,
    completionSequence: 0,
    closeOverlayFn: null,

    startScanForPdf: async (pdfId) => {
      enqueueScan({ pdfId })
    },

    startScanForSource: async (pdfId, sourceId) => {
      enqueueScan({ pdfId, sourceIds: [sourceId] })
    },

    removePendingScan: (id) => {
      set(state => ({
        pendingScans: state.pendingScans.filter(p => p.id !== id),
      }))
    },

    clearPendingScans: () => {
      set({ pendingScans: [] })
    },

    skipCurrentScan: () => {
      scanGeneration++
      preparingScan = false
      activeScanPdfId = null
      activeScanSourceIds = null
      get().closeOverlayFn?.()
      scholarScanner.skipCurrent()
      const hasMore = get().pendingScans.length > 0
      set({
        status: hasMore ? 'scanning' : 'idle',
        phase: 'idle',
        activePdfId: null,
        activeSourceIds: null,
        activeSourceId: null,
        queue: [],
        totalInQueue: 0,
        currentIndex: 0,
        captchaUrl: null,
      })
      if (hasMore) {
        queueMicrotask(() => void runNextScan())
      }
    },

    cancelScan: () => {
      scanGeneration++
      preparingScan = false
      activeScanPdfId = null
      activeScanSourceIds = null
      get().closeOverlayFn?.()
      set({
        pendingScans: [],
        activePdfId: null,
        activeSourceIds: null,
        activeSourceId: null,
        phase: 'idle',
        captchaUrl: null,
      })
      scholarScanner.cancel()
    },

    resumeAfterCaptcha: (preExtractedCandidates) => {
      set({ captchaUrl: null })
      scholarScanner.resumeAfterCaptcha(preExtractedCandidates)
    },

    setCloseOverlayFn: (fn) => set({ closeOverlayFn: fn }),
  }
})
