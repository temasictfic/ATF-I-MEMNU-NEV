import { create } from 'zustand'
import type {
  VerificationResult, PdfVerificationSummary, VerifyStatus,
  SourceRectangle, SourceVerifyProgress, DbCheckStatus, DbCheckEntry,
  DecisionTag,
} from '../api/types'
import { api } from '../api/rest-client'
import { wsClient } from '../api/ws-client'
import { POLL_INTERVAL_MS } from '../constants/timings'
import { sanitizeSourceText } from '../utils/source-text'
import { reconcileCheckedDbsWithResults, upsertDbCheck } from '../utils/status-helpers'
import { effectiveTagOn, effectiveDecisionTag, shouldVerifyNonValid } from '../verification/tagState'
import {
  buildExclusionConfig,
  computeExclusion,
  normalizeExclusionCacheKey,
} from '../verification/exclusion'
import { getMuafReasons } from '../verification/muaf-reasons'
import { useSettingsStore } from './settings-store'
import { useSourcesStore } from './sources-store'

type CardSortKey = 'status' | 'ref' | 'enabled' | 'decision' | 'manual'
type PdfSortKey = 'name' | 'status' | 'high' | 'medium' | 'low' | 'valid' | 'citation' | 'fabricated' | 'free'

interface VerificationState {
  resultsByPdf: Record<string, Record<string, VerificationResult>>
  summaries: Record<string, PdfVerificationSummary>
  sourceProgress: Record<string, SourceVerifyProgress>
  // Source IDs the user asked to cancel. The WS event listeners ignore
  // late-arriving events (verify_started, verify_db_checking, verify_db_checked,
  // verify_source_done) for these sources so optimistic cancel updates aren't
  // overwritten by tasks that were mid-flight on the backend. Cleared per
  // source when verification is restarted for that source.
  cancelledSourceIds: Set<string>
  // Tracks the currently-active backend job_id for each source / PDF. Set
  // synchronously by start* actions; checked by WS handlers to drop late
  // events from a superseded run. This makes cancelSource → reverify safe
  // even when the cancelled run's late `verify_source_done` arrives after
  // the cancel-flag has been cleared by the new run.
  activeJobIdBySource: Record<string, string>
  activeJobIdByPdf: Record<string, string>
  // Snapshot of each source's result taken at the moment a re-run starts.
  // Used by cancel actions to instantly restore the pre-rerun state (status
  // colour, best_match, decision tag, etc.) for sources that didn't actually
  // finish in the new run — so Stop reverts queued sources to their prior
  // appearance without a backend round-trip. Entry is cleared when the
  // source receives a fresh verify_completed in the new run, or on cancel
  // restoration.
  priorResultsByPdf: Record<string, Record<string, VerificationResult>>
  // Last source whose verification crashed in the backend (not a "no match"
  // verdict). The card is restored to its previous state; the page shows a
  // toast. `seq` changes on every failure so repeated ones still notify.
  lastSourceFailure: { pdfId: string; sourceId: string; message: string; seq: number } | null
  selectedSourceId: string | null
  verifyTexts: Record<string, string>
  sourceOriginalTexts: Record<string, string>
  enabledSources: Record<string, boolean>
  sourceOrder: Record<string, string[]>
  cardSortKey: CardSortKey
  cardSortAsc: boolean
  pdfSortKey: PdfSortKey
  pdfSortAsc: boolean
  pdfOrder: string[]
  verifyCutoffIndex: number

  selectSource: (id: string | null) => void
  setVerifyCutoffIndex: (n: number) => void
  setVerifyText: (sourceId: string, text: string) => void
  resetVerifyText: (sourceId: string) => void
  toggleSourceEnabled: (sourceId: string) => void
  setAllEnabled: (pdfId: string, enabled: boolean) => void
  clearEnabledOverrides: (pdfId: string) => void
  reorderPdfs: (fromIndex: number, toIndex: number, baseOrder: string[]) => void
  freezePdfOrder: (baseOrder: string[]) => void
  toggleCardSort: (key: CardSortKey) => void
  togglePdfSort: (key: PdfSortKey) => void
  initSourceVerifyState: (pdfId: string, sources: SourceRectangle[]) => void
  startVerification: (pdfIds: string[]) => Promise<boolean>
  startVerificationNonValidForPdf: (pdfId: string) => Promise<boolean>
  reverifySource: (pdfId: string, sourceId: string, text?: string) => Promise<boolean>
  overrideStatus: (pdfId: string, sourceId: string, status: 'high' | 'medium' | 'low') => Promise<void>
  toggleTag: (pdfId: string, sourceId: string, tag: 'authors' | 'year' | 'title' | 'journal' | 'doi/arXiv') => Promise<void>
  cycleDecisionTag: (pdfId: string, sourceId: string) => Promise<void>
  setDecisionTag: (pdfId: string, sourceId: string, tag: DecisionTag) => Promise<void>
  cancelAll: () => Promise<void>
  cancelPdf: (pdfId: string) => Promise<void>
  cancelSource: (sourceId: string) => Promise<void>
  loadResults: (pdfId: string) => Promise<void>
}

interface PollingState {
  jobId: string
  pdfIds: string[]
  errors: number
  timer: ReturnType<typeof setTimeout> | null
  busy: boolean
}

// REST polling is the fallback for missed WebSocket events. It used to tick
// every 5 s even while the WebSocket was healthy, ticks could overlap, and
// it stopped for good after 3 errors, so a WS drop during a backend hiccup
// left cards "in progress" until the PDF was reopened. Now:
//   - 5 s while the WebSocket is down, 30 s as a safety net while it's up;
//   - errors back off (up to 60 s) but never stop polling;
//   - a WebSocket reconnect triggers an immediate re-sync;
//   - ticks are chained with setTimeout, so they never overlap.
const SAFETY_POLL_INTERVAL_MS = 30_000
const MAX_POLL_BACKOFF_MS = 60_000
let wsConnected = false

// Active REST fallback pollers keyed by jobId so starting a single-source
// reverify never cancels polling for a concurrent multi-PDF batch.
const activePollers = new Map<string, PollingState>()

function stopPolling(jobId?: string): void {
  if (jobId !== undefined) {
    const current = activePollers.get(jobId)
    if (current) {
      if (current.timer) clearTimeout(current.timer)
      activePollers.delete(jobId)
    }
    return
  }
  for (const current of activePollers.values()) {
    if (current.timer) clearTimeout(current.timer)
  }
  activePollers.clear()
}

function nextPollDelay(current: PollingState): number {
  if (current.errors > 0) {
    return Math.min(POLL_INTERVAL_MS * 2 ** current.errors, MAX_POLL_BACKOFF_MS)
  }
  return wsConnected ? SAFETY_POLL_INTERVAL_MS : POLL_INTERVAL_MS
}

function schedulePoll(current: PollingState, delayMs: number): void {
  if (activePollers.get(current.jobId) !== current) return
  if (current.timer) clearTimeout(current.timer)
  current.timer = setTimeout(() => void runPollTick(current), delayMs)
}

async function runPollTick(current: PollingState): Promise<void> {
  if (activePollers.get(current.jobId) !== current || current.busy) return
  current.busy = true
  try {
    await pollTick(current)
  } finally {
    current.busy = false
  }
  if (activePollers.get(current.jobId) === current) {
    schedulePoll(current, nextPollDelay(current))
  }
}

/** Re-sync now (e.g. right after the WebSocket reconnects). */
function pollNow(): void {
  for (const current of activePollers.values()) {
    schedulePoll(current, 0)
  }
}

function startPolling(pdfIds: string[], jobId: string): void {
  stopPolling(jobId)
  const current: PollingState = { jobId, pdfIds, errors: 0, timer: null, busy: false }
  activePollers.set(jobId, current)
  schedulePoll(current, POLL_INTERVAL_MS)
}

async function pollTick(current: PollingState): Promise<void> {
    const isActive = () => activePollers.get(current.jobId) === current
    try {
      // Check local state first — WS events may have already completed everything
      const localState = useVerificationStore.getState()
      const localDone = current.pdfIds.every(pdfId => {
        const pdfResults = localState.resultsByPdf[pdfId] ?? {}
        const vals = Object.values(pdfResults)
        return vals.length > 0 && vals.every(r => r.status !== 'in_progress')
      })
      if (localDone) {
        if (!isActive()) return
        // Mark summaries as completed and stop
        useVerificationStore.setState(state => {
          const next = { ...state.summaries }
          for (const pdfId of current.pdfIds) {
            if (next[pdfId] && !next[pdfId].completed) {
              next[pdfId] = { ...next[pdfId], in_progress: 0, completed: true }
            }
          }
          return { summaries: next }
        })
        if (isActive()) stopPolling(current.jobId)
        return
      }

      const statusResp = await api.verifyStatus(current.jobId)
      if (!isActive()) return
      useVerificationStore.setState(state => {
        const next = { ...state.summaries }
        for (const s of statusResp.pdfs) {
          const localInProgress = Object.values(state.resultsByPdf[s.pdf_id] ?? {})
            .filter(result => result.status === 'in_progress').length
          // A completed backend summary is not enough to advance Verify All:
          // a dropped verify_source_done event can leave a local row running.
          // Keep the PDF pending until the authoritative results fetch below
          // has reconciled every source.
          next[s.pdf_id] = {
            ...s,
            in_progress: Math.max(s.in_progress, localInProgress),
            completed: s.completed && localInProgress === 0,
          }
        }
        return { summaries: next }
      })

      for (const pdfId of current.pdfIds) {
        try {
          const resultResp = await api.verifyResults(pdfId)
          if (!isActive()) return
          const newResults = resultResp.results
          const latestState = useVerificationStore.getState()
          const prevResults = latestState.resultsByPdf[pdfId] ?? {}

          // Merge per sourceId instead of replacing wholesale so we never
          // clobber locally cancelled sources or newer in_progress runs from
          // a different jobId.
          const mergedResults: Record<string, VerificationResult> = { ...prevResults }
          let hasChanges = false
          const settledIds: string[] = []
          const startedIds: string[] = []
          for (const [sid, incoming] of Object.entries(newResults)) {
            if (latestState.cancelledSourceIds.has(sid)) continue
            const prev = prevResults[sid]
            const activeJob = latestState.activeJobIdBySource[sid]
            if (
              prev?.status === 'in_progress'
              && activeJob
              && activeJob !== current.jobId
            ) {
              continue
            }
            if (incoming.status === 'in_progress' && !latestState.sourceProgress[sid]?.started) {
              startedIds.push(sid)
              hasChanges = true
            }
            if (
              !prev
              || incoming.status !== prev.status
              || (incoming.databases_searched?.length ?? 0) !== (prev.databases_searched?.length ?? 0)
              || (incoming.best_match?.score ?? null) !== (prev.best_match?.score ?? null)
            ) {
              mergedResults[sid] = incoming
              hasChanges = true
              if (incoming.status !== 'in_progress') settledIds.push(sid)
            }
          }

          if (hasChanges) {
            const backendSummary = statusResp.pdfs.find(s => s.pdf_id === pdfId)
            useVerificationStore.setState(state => {
              const nextPrior = state.priorResultsByPdf[pdfId]
                ? { ...state.priorResultsByPdf[pdfId] }
                : undefined
              const nextProgress = { ...state.sourceProgress }
              for (const sid of startedIds) {
                nextProgress[sid] = {
                  ...(nextProgress[sid] ?? { currentDb: null, checkedDbs: [] }),
                  started: true,
                }
              }
              for (const sid of settledIds) {
                if (nextPrior) delete nextPrior[sid]
                if (nextProgress[sid]?.currentDb) {
                  nextProgress[sid] = { ...nextProgress[sid], currentDb: null }
                }
              }
              return {
                resultsByPdf: { ...state.resultsByPdf, [pdfId]: mergedResults },
                sourceProgress: nextProgress,
                priorResultsByPdf: nextPrior
                  ? { ...state.priorResultsByPdf, [pdfId]: nextPrior }
                  : state.priorResultsByPdf,
                summaries: backendSummary
                  ? {
                      ...state.summaries,
                      [pdfId]: {
                        ...backendSummary,
                        completed: backendSummary.completed
                          && Object.values(mergedResults).every(r => r.status !== 'in_progress'),
                      },
                    }
                  : state.summaries,
              }
            })
          }
        } catch {
          // Individual PDF result fetch failed, skip
        }
      }

      const allDone = statusResp.pdfs.length > 0 && statusResp.pdfs.every(s => s.completed)
      const localResultsDone = current.pdfIds.every(pdfId =>
        Object.values(useVerificationStore.getState().resultsByPdf[pdfId] ?? {})
          .every(result => result.status !== 'in_progress')
      )
      if (allDone && localResultsDone && isActive()) stopPolling(current.jobId)
      // Successful tick — reset only this job's consecutive-error counter.
      if (isActive()) current.errors = 0
    } catch (e) {
      if (!isActive()) return
      current.errors++
      // Backend unreachable (restart, hiccup): back off, but keep going so
      // the run's results are reconciled once it is back.
      console.warn(`[Poll] Polling error #${current.errors}, retrying with backoff:`, e)
    }
}

// Track recently superseded job IDs so late WS events from an older run are
// still rejected while a replacement run's HTTP request is in flight under a
// `pending-*` sentinel.
const retiredJobIds = new Set<string>()
function retireJobId(jobId: string | undefined): void {
  if (!jobId || jobId.startsWith('pending-')) return
  retiredJobIds.add(jobId)
  if (retiredJobIds.size > 200) {
    const oldest = retiredJobIds.values().next().value
    if (oldest !== undefined) retiredJobIds.delete(oldest)
  }
}

// --- Store ---

export const useVerificationStore = create<VerificationState>()((rawSet, get) => {
  // Every action applies the queued WebSocket updates first, so a reset or a
  // cancel can't be overwritten by an event that arrived just before it.
  const set: typeof rawSet = ((...args: Parameters<typeof rawSet>) => {
    flushWsUpdates()
    ;(rawSet as (...a: Parameters<typeof rawSet>) => void)(...args)
  }) as typeof rawSet
  return {
  resultsByPdf: {},
  summaries: {},
  sourceProgress: {},
  cancelledSourceIds: new Set<string>(),
  lastSourceFailure: null,
  activeJobIdBySource: {},
  activeJobIdByPdf: {},
  priorResultsByPdf: {},
  selectedSourceId: null,
  verifyTexts: {},
  sourceOriginalTexts: {},
  enabledSources: {},
  sourceOrder: {},
  cardSortKey: 'ref' as CardSortKey,
  cardSortAsc: true,
  pdfSortKey: 'name' as PdfSortKey,
  pdfSortAsc: true,
  pdfOrder: [],
  verifyCutoffIndex: Number.POSITIVE_INFINITY,

  selectSource: (id) => set({ selectedSourceId: id }),

  setVerifyCutoffIndex: (n) => set({ verifyCutoffIndex: n < 0 ? 0 : n }),

  setVerifyText: (sourceId, text) =>
    set(state => ({ verifyTexts: { ...state.verifyTexts, [sourceId]: text } })),

  resetVerifyText: (sourceId) =>
    set(state => ({
      verifyTexts: {
        ...state.verifyTexts,
        [sourceId]: state.sourceOriginalTexts[sourceId] ?? '',
      },
    })),

  toggleSourceEnabled: (sourceId) =>
    set(state => {
      // Flip the *effective* Muaf state — not just the boolean. For an
      // auto-Muaf card with no override yet, the first click sets `true`
      // (force enable, hides Muaf); the next click sets `false` (user
      // disable, but auto reason still wins for display per
      // computeExclusion's priority).
      const override = state.enabledSources[sourceId]
      let next: boolean
      if (override === true) {
        next = false
      } else if (override === false) {
        next = true
      } else {
        const text = state.verifyTexts[sourceId] ?? state.sourceOriginalTexts[sourceId] ?? ''
        const ss = useSettingsStore.getState()
        const info = computeExclusion(
          text,
          undefined,
          ss.exclusionEntries,
          getMuafReasons(),
          buildExclusionConfig(ss.settings, ss.mlExclusionReady),
          ss.mlPredictions[normalizeExclusionCacheKey(text)],
        )
        next = info.excluded
      }
      return {
        enabledSources: { ...state.enabledSources, [sourceId]: next },
      }
    }),

  setAllEnabled: (pdfId, enabled) =>
    set(state => {
      const order = state.sourceOrder[pdfId] ?? []
      const updated = { ...state.enabledSources }
      for (const id of order) updated[id] = enabled
      return { enabledSources: updated }
    }),

  clearEnabledOverrides: (pdfId) =>
    set(state => {
      const order = state.sourceOrder[pdfId] ?? []
      const updated = { ...state.enabledSources }
      for (const id of order) delete updated[id]
      return { enabledSources: updated }
    }),

  reorderPdfs: (fromIndex, toIndex, baseOrder) =>
    set(() => {
      const order = [...baseOrder]
      const [moved] = order.splice(fromIndex, 1)
      order.splice(toIndex, 0, moved)
      return { pdfOrder: order, pdfSortKey: 'free' }
    }),

  freezePdfOrder: (baseOrder) =>
    set(() => ({ pdfOrder: [...baseOrder], pdfSortKey: 'free' })),

  toggleCardSort: (key) =>
    set(state => {
      if (state.cardSortKey === key) return { cardSortAsc: !state.cardSortAsc }
      return { cardSortKey: key, cardSortAsc: false }
    }),

  togglePdfSort: (key) =>
    set(state => {
      if (state.pdfSortKey === key) return { pdfSortAsc: !state.pdfSortAsc }
      return { pdfSortKey: key, pdfSortAsc: false }
    }),

  initSourceVerifyState: (pdfId, sources) =>
    set(state => {
      const texts = { ...state.verifyTexts }
      const originals = { ...state.sourceOriginalTexts }
      const enabled = { ...state.enabledSources }
      const currentSourceIds = new Set(sources.map(s => s.id))

      for (const source of sources) {
        const cleanedSourceText = sanitizeSourceText(source.text)
        const prevOriginal = originals[source.id]
        const currentText = texts[source.id]

        if (prevOriginal === undefined) {
          // New source — initialize both
          texts[source.id] = cleanedSourceText
        } else if (currentText === prevOriginal) {
          // User hasn't edited — sync from parsing page
          texts[source.id] = cleanedSourceText
        }
        // else: user has edited (currentText !== prevOriginal) — keep user's edit

        // Always update original to latest parsing text
        originals[source.id] = cleanedSourceText

        // Leave `enabled[source.id]` unset for new sources. The renderer
        // treats missing entries as "follow auto-Muaf detection" — text
        // matching the exclusion list, or non-DOI URL, makes the card
        // Muaf without an explicit user choice. An entry of `true` means
        // "user force-enabled, override Muaf"; `false` means "user
        // disabled". See verification/exclusion.ts.
      }

      // Clean up stale entries for sources that no longer exist
      const prevOrder = state.sourceOrder[pdfId] ?? []
      for (const oldId of prevOrder) {
        if (!currentSourceIds.has(oldId)) {
          delete texts[oldId]
          delete originals[oldId]
          delete enabled[oldId]
        }
      }

      // IDs are content-addressed: any text edit or merge produces a new
      // ID that isn't in the results map, so filtering by ID presence is
      // enough to drop stale entries. Unrelated sources keep their
      // cached best_match across parse fixes instead of being wiped.
      let updatedResults = state.resultsByPdf
      const pdfResults = state.resultsByPdf[pdfId]
      if (pdfResults) {
        const cleaned: Record<string, VerificationResult> = {}
        for (const id of currentSourceIds) {
          if (pdfResults[id]) cleaned[id] = pdfResults[id]
        }
        if (Object.keys(cleaned).length !== Object.keys(pdfResults).length) {
          updatedResults = { ...state.resultsByPdf, [pdfId]: cleaned }
        }
      }

      const order = sources.map(s => s.id)

      // Recompute summary if results changed
      let updatedSummaries = state.summaries
      if (updatedResults !== state.resultsByPdf) {
        const results = updatedResults[pdfId] ?? {}
        const count = Object.keys(results).length
        let high = 0, medium = 0, low = 0
        for (const r of Object.values(results)) {
          if (r.status === 'high') high++
          else if (r.status === 'medium') medium++
          else if (r.status === 'low') low++
        }
        updatedSummaries = {
          ...state.summaries,
          [pdfId]: {
            pdf_id: pdfId, high, medium, low,
            in_progress: 0, total: count, completed: count > 0,
          },
        }
      }

      return {
        verifyTexts: texts,
        sourceOriginalTexts: originals,
        enabledSources: enabled,
        sourceOrder: { ...state.sourceOrder, [pdfId]: order },
        resultsByPdf: updatedResults,
        summaries: updatedSummaries,
      }
    }),

  startVerification: async (pdfIds) => {
    // Snapshot the pieces of state we're about to mutate optimistically so
    // we can roll back ONLY the targeted pdfIds/sources if the backend call
    // fails — without clobbering concurrent updates to unrelated PDFs.
    let rollback: {
      summaries: Record<string, PdfVerificationSummary>
      sourceProgress: Record<string, SourceVerifyProgress>
      resultsByPdf: Record<string, Record<string, VerificationResult>>
      cancelledSourceIds: Set<string>
      priorResultsByPdf: Record<string, Record<string, VerificationResult>>
      activeJobIdBySource: Record<string, string>
      activeJobIdByPdf: Record<string, string>
    } | null = null
    let pendingJobId = ''
    const trackedSources: string[] = []
    const trackedPdfs: string[] = pdfIds.slice()
    try {
      const sourcesByPdf = useSourcesStore.getState().sourcesByPdf
      const initialVerifyTexts = get().verifyTexts
      const batchTextsToClassify: string[] = []
      for (const pdfId of pdfIds) {
        for (const source of sourcesByPdf[pdfId] ?? []) {
          const text = initialVerifyTexts[source.id] ?? sanitizeSourceText(source.text ?? '')
          if (text) batchTextsToClassify.push(text)
        }
      }
      await useSettingsStore.getState().classifyExclusionTexts(batchTextsToClassify)

      // Re-read after awaiting classification in case user edited text or toggled sources.
      const { verifyTexts, enabledSources } = get()
      const texts: Record<string, string> = {}
      // verifyTexts are already cleaned (sanitized once when initialised
      // from the source, or edited by the user). Cleaning them again here ate
      // text: "[12] 3-D printing" is shown as "3-D printing" and was sent as
      // "D printing". The backend uses these texts as-is.
      for (const [sourceId, text] of Object.entries(verifyTexts)) {
        texts[sourceId] = text.trim()
      }

      const settingsState = useSettingsStore.getState()
      const exclusionEntries = settingsState.exclusionEntries
      const exclusionConfig = buildExclusionConfig(settingsState.settings, settingsState.mlExclusionReady)
      const mlPredictions = settingsState.mlPredictions
      const muafReasons = getMuafReasons()
      const excludedSet = new Set<string>()
      for (const pdfId of pdfIds) {
        const sources = sourcesByPdf[pdfId] ?? []
        for (const source of sources) {
          const text = verifyTexts[source.id] ?? sanitizeSourceText(source.text ?? '')
          const info = computeExclusion(
            text,
            enabledSources[source.id],
            exclusionEntries,
            muafReasons,
            exclusionConfig,
            mlPredictions[normalizeExclusionCacheKey(text)],
          )
          if (info.excluded) excludedSet.add(source.id)
        }
      }
      const excludedIds = Array.from(excludedSet)

      // Capture rollback right before optimistic mutation (after pre-flight awaits).
      {
        const s = get()
        rollback = {
          summaries: s.summaries,
          sourceProgress: s.sourceProgress,
          resultsByPdf: s.resultsByPdf,
          cancelledSourceIds: s.cancelledSourceIds,
          priorResultsByPdf: s.priorResultsByPdf,
          activeJobIdBySource: s.activeJobIdBySource,
          activeJobIdByPdf: s.activeJobIdByPdf,
        }
      }

      // Sentinel job_id installed synchronously *before* the API call so any
      // late events from a superseded run can't sneak through the WS-handler
      // filter during the API round-trip — the sentinel won't match any real
      // backend job_id (which is an 8-char UUID), so events with the OLD
      // job_id are dropped. Replaced with the real job_id once the API
      // returns. See the WS handlers' job-id check.
      pendingJobId = `pending-${Math.random().toString(36).slice(2)}`

      // Clear progress and summaries BEFORE the API call so we don't
      // race with WebSocket events that arrive during the await.
      // Also eagerly create sourceProgress + in_progress results for all
      // enabled sources so dots appear immediately.
      set(state => {
        const summaries = { ...state.summaries }
        const newProgress: Record<string, SourceVerifyProgress> = {
          ...state.sourceProgress,
        }
        const newResults: Record<string, Record<string, VerificationResult>> = { ...state.resultsByPdf }
        const newPriorResults: Record<string, Record<string, VerificationResult>> = { ...state.priorResultsByPdf }
        // Clear cancelled flags for sources we are about to re-run so late
        // events from the *previous* run no longer suppress this new run.
        const nextCancelled = new Set(state.cancelledSourceIds)
        const newJobIdBySource = { ...state.activeJobIdBySource }
        const newJobIdByPdf = { ...state.activeJobIdByPdf }
        for (const id of pdfIds) {
          summaries[id] = {
            pdf_id: id, high: 0, medium: 0, low: 0,
            in_progress: 0, total: 0, completed: false,
          }
          newJobIdByPdf[id] = pendingJobId
          // Create progress + in_progress result for each enabled source.
          // Preserve existing results for excluded (disabled) sources.
          const order = state.sourceOrder[id] ?? []
          const prevPdfResults = state.resultsByPdf[id] ?? {}
          newResults[id] = {}
          const pdfPriorSnapshot = { ...(state.priorResultsByPdf[id] ?? {}) }
          for (const sourceId of order) {
            if (excludedSet.has(sourceId) || state.enabledSources[sourceId] === false) {
              if (prevPdfResults[sourceId]) {
                newResults[id][sourceId] = prevPdfResults[sourceId]
              }
              continue
            }
            nextCancelled.delete(sourceId)
            retireJobId(newJobIdBySource[sourceId])
            newJobIdBySource[sourceId] = pendingJobId
            trackedSources.push(sourceId)
            newProgress[sourceId] = { currentDb: null, checkedDbs: [], started: false }
            // Preserve prior fields (best_match, problem_tags, etc.) so the
            // UI keeps showing the last-known-good decision tag while the
            // re-run is in flight, and so a Stop mid-run leaves queued
            // sources looking like they did before — instead of empty
            // results that classify as 'fabricated'.
            const prev = prevPdfResults[sourceId]
            // Snapshot the pre-rerun result so cancel can restore the row
            // (status colour included) without a backend round-trip. Skip
            // sources that don't have a settled prior result yet.
            if (prev && prev.status !== 'in_progress') {
              pdfPriorSnapshot[sourceId] = prev
            }
            newResults[id][sourceId] = prev
              ? {
                  ...prev,
                  source_id: sourceId,
                  status: 'in_progress' as VerifyStatus,
                  all_results: [],
                  databases_searched: [],
                }
              : {
                  source_id: sourceId,
                  status: 'in_progress' as VerifyStatus,
                  problem_tags: [],
                  url_liveness: {},
                  all_results: [],
                  databases_searched: [],
                }
          }
          newPriorResults[id] = pdfPriorSnapshot
        }
        return {
          summaries,
          sourceProgress: newProgress,
          resultsByPdf: newResults,
          cancelledSourceIds: nextCancelled,
          priorResultsByPdf: newPriorResults,
          activeJobIdBySource: newJobIdBySource,
          activeJobIdByPdf: newJobIdByPdf,
        }
      })

      const response = await api.verifyBatch(pdfIds, texts, excludedIds)

      // Swap the sentinel for the real job_id via rawSet *before* flushing
      // queued WS updates, so early events from the newly spawned backend task
      // pass the job-ID filter instead of being dropped against `pending-*`.
      rawSet(state => {
        const bySource = { ...state.activeJobIdBySource }
        const byPdf = { ...state.activeJobIdByPdf }
        for (const id of trackedSources) {
          if (bySource[id] === pendingJobId) bySource[id] = response.job_id
        }
        for (const id of trackedPdfs) {
          if (byPdf[id] === pendingJobId) byPdf[id] = response.job_id
        }
        return { activeJobIdBySource: bySource, activeJobIdByPdf: byPdf }
      })
      flushWsUpdates()

      startPolling(pdfIds, response.job_id)
      return true
    } catch (e) {
      console.error('Failed to start verification:', e)
      if (pendingJobId && rollback) {
        const rb = rollback
        set(state => {
          const summaries = { ...state.summaries }
          const resultsByPdf = { ...state.resultsByPdf }
          const priorResultsByPdf = { ...state.priorResultsByPdf }
          const activeJobIdByPdf = { ...state.activeJobIdByPdf }
          const sourceProgress = { ...state.sourceProgress }
          const cancelledSourceIds = new Set(state.cancelledSourceIds)
          const activeJobIdBySource = { ...state.activeJobIdBySource }

          for (const id of trackedPdfs) {
            if (state.activeJobIdByPdf[id] !== pendingJobId) continue
            if (id in rb.summaries) summaries[id] = rb.summaries[id]
            else delete summaries[id]
            if (id in rb.resultsByPdf) resultsByPdf[id] = rb.resultsByPdf[id]
            else delete resultsByPdf[id]
            if (id in rb.priorResultsByPdf) priorResultsByPdf[id] = rb.priorResultsByPdf[id]
            else delete priorResultsByPdf[id]
            if (id in rb.activeJobIdByPdf) activeJobIdByPdf[id] = rb.activeJobIdByPdf[id]
            else delete activeJobIdByPdf[id]
          }
          for (const sid of trackedSources) {
            if (state.activeJobIdBySource[sid] !== pendingJobId) continue
            if (sid in rb.sourceProgress) sourceProgress[sid] = rb.sourceProgress[sid]
            else delete sourceProgress[sid]
            if (rb.cancelledSourceIds.has(sid)) cancelledSourceIds.add(sid)
            else cancelledSourceIds.delete(sid)
            if (sid in rb.activeJobIdBySource) activeJobIdBySource[sid] = rb.activeJobIdBySource[sid]
            else delete activeJobIdBySource[sid]
          }
          return {
            summaries,
            resultsByPdf,
            priorResultsByPdf,
            activeJobIdByPdf,
            sourceProgress,
            cancelledSourceIds,
            activeJobIdBySource,
          }
        })
      }
      return false
    }
  },

  startVerificationNonValidForPdf: async (pdfId) => {
    let rollback: {
      summaries: Record<string, PdfVerificationSummary>
      sourceProgress: Record<string, SourceVerifyProgress>
      resultsByPdf: Record<string, Record<string, VerificationResult>>
      priorResultsByPdf: Record<string, Record<string, VerificationResult>>
      cancelledSourceIds: Set<string>
      activeJobIdBySource: Record<string, string>
      activeJobIdByPdf: Record<string, string>
    } | null = null
    let pendingJobId = ''
    let trackedSources: string[] = []
    try {
      const { verifyTexts, sourceOrder, resultsByPdf } = get()
      const orderedIds = sourceOrder[pdfId] ?? []
      const knownResultIds = Object.keys(resultsByPdf[pdfId] ?? {})
      const sourceIds = orderedIds.length > 0
        ? orderedIds
        : knownResultIds

      if (sourceIds.length === 0) return false

      // Filter out Muaf sources alongside user-disabled and already-Valid
      // ones. Without this, "verify non-Valid" would still queue auto-Muaf
      // cards (word match / non-DOI URL) — the same gate the full-batch
      // and single-source paths apply.
      const sourcesByPdf = useSourcesStore.getState().sourcesByPdf[pdfId] ?? []
      const sourceTextById = new Map(sourcesByPdf.map(s => [s.id, sanitizeSourceText(s.text ?? '')]))
      const toClassify = sourceIds
        .map(sid => verifyTexts[sid] ?? sourceTextById.get(sid) ?? '')
        .filter(Boolean)
      await useSettingsStore.getState().classifyExclusionTexts(toClassify)

      // Re-read after awaiting classification so edited texts and toggles are fresh.
      const latestState = get()
      const latestVerifyTexts = latestState.verifyTexts
      const latestEnabledSources = latestState.enabledSources
      const latestResultsByPdf = latestState.resultsByPdf
      const texts: Record<string, string> = {}
      // verifyTexts are already cleaned (sanitized once when initialised
      // from the source, or edited by the user). Cleaning them again here ate
      // text: "[12] 3-D printing" is shown as "3-D printing" and was sent as
      // "D printing". The backend uses these texts as-is.
      for (const [sourceId, text] of Object.entries(latestVerifyTexts)) {
        texts[sourceId] = text.trim()
      }
      const settingsState = useSettingsStore.getState()
      const exclusionEntries = settingsState.exclusionEntries
      const exclusionConfig = buildExclusionConfig(settingsState.settings, settingsState.mlExclusionReady)
      const mlPredictions = settingsState.mlPredictions
      const muafReasons = getMuafReasons()

      const includeIds = sourceIds.filter(sourceId => {
        const result = latestResultsByPdf[pdfId]?.[sourceId]
        if (!shouldVerifyNonValid(result)) return false
        const text = latestVerifyTexts[sourceId] ?? sourceTextById.get(sourceId) ?? ''
        const info = computeExclusion(
          text,
          latestEnabledSources[sourceId],
          exclusionEntries,
          muafReasons,
          exclusionConfig,
          mlPredictions[normalizeExclusionCacheKey(text)],
        )
        return !info.excluded
      })

      if (includeIds.length === 0) return false

      const includeSet = new Set(includeIds)
      const excludedIds = sourceIds.filter(sourceId => !includeSet.has(sourceId))

      // Capture rollback right before optimistic mutation (after pre-flight awaits).
      {
        const s = get()
        rollback = {
          summaries: s.summaries,
          sourceProgress: s.sourceProgress,
          resultsByPdf: s.resultsByPdf,
          priorResultsByPdf: s.priorResultsByPdf,
          cancelledSourceIds: s.cancelledSourceIds,
          activeJobIdBySource: s.activeJobIdBySource,
          activeJobIdByPdf: s.activeJobIdByPdf,
        }
      }

      // Initialize verify log batch for this targeted run.

      // Sentinel job_id installed before the API call — see startVerification
      // for the rationale. Replaced with the real job_id after the response.
      pendingJobId = `pending-${Math.random().toString(36).slice(2)}`
      trackedSources = includeIds.slice()

      set(state => {
        const pdfResults = { ...(state.resultsByPdf[pdfId] ?? {}) }
        const sourceProgress = { ...state.sourceProgress }
        const pdfPriorSnapshot = { ...(state.priorResultsByPdf[pdfId] ?? {}) }
        // Clear the cancelled-flag for sources we're about to re-run so late
        // events from the *previous* run no longer suppress this new run's
        // WS updates. Mirrors startVerification / reverifySource.
        const nextCancelled = new Set(state.cancelledSourceIds)
        const newJobIdBySource = { ...state.activeJobIdBySource }

        for (const sourceId of includeIds) {
          nextCancelled.delete(sourceId)
          newJobIdBySource[sourceId] = pendingJobId
          // Preserve prior fields so a re-run on an already-verified source
          // keeps showing the last-known-good decision tag during in_progress
          // and on Stop, instead of flashing as 'fabricated'.
          const prev = pdfResults[sourceId]
          // Snapshot the pre-rerun result so cancel can restore the row
          // without a backend round-trip.
          if (prev && prev.status !== 'in_progress') {
            pdfPriorSnapshot[sourceId] = prev
          }
          pdfResults[sourceId] = prev
            ? {
                ...prev,
                source_id: sourceId,
                status: 'in_progress' as VerifyStatus,
                all_results: [],
                databases_searched: [],
              }
            : {
                source_id: sourceId,
                status: 'in_progress' as VerifyStatus,
                problem_tags: [],
                url_liveness: {},
                all_results: [],
                databases_searched: [],
              }
          sourceProgress[sourceId] = { currentDb: null, checkedDbs: [], started: false }
        }

        let high = 0, medium = 0, low = 0, inProgress = 0
        for (const r of Object.values(pdfResults)) {
          if (r.status === 'high') high++
          else if (r.status === 'medium') medium++
          else if (r.status === 'low') low++
          else if (r.status === 'in_progress') inProgress++
        }

        return {
          resultsByPdf: {
            ...state.resultsByPdf,
            [pdfId]: pdfResults,
          },
          sourceProgress,
          summaries: {
            ...state.summaries,
            [pdfId]: {
              pdf_id: pdfId,
              high,
              medium,
              low,
              in_progress: inProgress,
              total: Object.keys(pdfResults).length,
              completed: false,
            },
          },
          priorResultsByPdf: {
            ...state.priorResultsByPdf,
            [pdfId]: pdfPriorSnapshot,
          },
          cancelledSourceIds: nextCancelled,
          activeJobIdBySource: newJobIdBySource,
          activeJobIdByPdf: (() => {
            retireJobId(state.activeJobIdByPdf[pdfId])
            return { ...state.activeJobIdByPdf, [pdfId]: pendingJobId }
          })(),
        }
      })

      const response = await api.verifyBatch([pdfId], texts, excludedIds)

      // Replace sentinel with real job_id before flushing queued WS events.
      rawSet(state => {
        const bySource = { ...state.activeJobIdBySource }
        const byPdf = { ...state.activeJobIdByPdf }
        for (const id of includeIds) {
          if (bySource[id] === pendingJobId) bySource[id] = response.job_id
        }
        if (byPdf[pdfId] === pendingJobId) byPdf[pdfId] = response.job_id
        return { activeJobIdBySource: bySource, activeJobIdByPdf: byPdf }
      })
      flushWsUpdates()

      startPolling([pdfId], response.job_id)
      return true
    } catch (e) {
      console.error('Failed to start non-Valid PDF verification:', e)
      if (pendingJobId && rollback) {
        const rb = rollback
        set(state => {
          const summaries = { ...state.summaries }
          const resultsByPdf = { ...state.resultsByPdf }
          const priorResultsByPdf = { ...state.priorResultsByPdf }
          const activeJobIdByPdf = { ...state.activeJobIdByPdf }
          const sourceProgress = { ...state.sourceProgress }
          const cancelledSourceIds = new Set(state.cancelledSourceIds)
          const activeJobIdBySource = { ...state.activeJobIdBySource }

          if (state.activeJobIdByPdf[pdfId] === pendingJobId) {
            if (pdfId in rb.summaries) summaries[pdfId] = rb.summaries[pdfId]
            else delete summaries[pdfId]
            if (pdfId in rb.resultsByPdf) resultsByPdf[pdfId] = rb.resultsByPdf[pdfId]
            else delete resultsByPdf[pdfId]
            if (pdfId in rb.priorResultsByPdf) priorResultsByPdf[pdfId] = rb.priorResultsByPdf[pdfId]
            else delete priorResultsByPdf[pdfId]
            if (pdfId in rb.activeJobIdByPdf) activeJobIdByPdf[pdfId] = rb.activeJobIdByPdf[pdfId]
            else delete activeJobIdByPdf[pdfId]
          }
          for (const sid of trackedSources) {
            if (state.activeJobIdBySource[sid] !== pendingJobId) continue
            if (sid in rb.sourceProgress) sourceProgress[sid] = rb.sourceProgress[sid]
            else delete sourceProgress[sid]
            if (rb.cancelledSourceIds.has(sid)) cancelledSourceIds.add(sid)
            else cancelledSourceIds.delete(sid)
            if (sid in rb.activeJobIdBySource) activeJobIdBySource[sid] = rb.activeJobIdBySource[sid]
            else delete activeJobIdBySource[sid]
          }
          return {
            summaries,
            resultsByPdf,
            priorResultsByPdf,
            activeJobIdByPdf,
            sourceProgress,
            cancelledSourceIds,
            activeJobIdBySource,
          }
        })
      }
      return false
    }
  },

  reverifySource: async (pdfId, sourceId, text) => {
    // Short-circuit if the card is Muaf (manually disabled or matched by
    // the exclusion list). Without this, a single-card Verify on a Muaf
    // card would queue work the batch gate already blocks.
    {
      const state = get()
      const sources = useSourcesStore.getState().sourcesByPdf[pdfId] ?? []
      const source = sources.find(s => s.id === sourceId)
      const sourceText = text ?? state.verifyTexts[sourceId] ?? sanitizeSourceText(source?.text ?? '')
      if (sourceText) {
        await useSettingsStore.getState().classifyExclusionTexts([sourceText])
      }
      const latestState = get()
      const ss = useSettingsStore.getState()
      const info = computeExclusion(
        sourceText,
        latestState.enabledSources[sourceId],
        ss.exclusionEntries,
        getMuafReasons(),
        buildExclusionConfig(ss.settings, ss.mlExclusionReady),
        ss.mlPredictions[normalizeExclusionCacheKey(sourceText)],
      )
      if (info.excluded) return false
    }
    const rollback = (() => {
      const s = get()
      return {
        resultsByPdf: s.resultsByPdf,
        sourceProgress: s.sourceProgress,
        cancelledSourceIds: s.cancelledSourceIds,
        priorResultsByPdf: s.priorResultsByPdf,
        activeJobIdBySource: s.activeJobIdBySource,
      }
    })()
    let pendingJobId = ''
    try {
      // Init a mini batch for single verify logging

      // Sentinel job_id installed before the API call so a late
      // verify_source_done from a just-cancelled prior run (which carries
      // the old job_id) gets dropped by the WS-handler filter — closing
      // the cancel-then-reverify race.
      pendingJobId = `pending-${Math.random().toString(36).slice(2)}`

      set(state => {
        const nextCancelled = new Set(state.cancelledSourceIds)
        nextCancelled.delete(sourceId)
        const prev = state.resultsByPdf[pdfId]?.[sourceId]
        const pdfPriorSnapshot = { ...(state.priorResultsByPdf[pdfId] ?? {}) }
        if (prev && prev.status !== 'in_progress') {
          pdfPriorSnapshot[sourceId] = prev
        }
        return {
          resultsByPdf: {
            ...state.resultsByPdf,
            [pdfId]: {
              ...(state.resultsByPdf[pdfId] ?? {}),
              [sourceId]: prev
                ? {
                    ...prev,
                    source_id: sourceId,
                    status: 'in_progress' as VerifyStatus,
                    all_results: [],
                    databases_searched: [],
                  }
                : {
                    source_id: sourceId,
                    status: 'in_progress' as VerifyStatus,
                    problem_tags: [],
                    url_liveness: {},
                    all_results: [],
                    databases_searched: [],
                  },
            },
          },
          sourceProgress: {
            ...state.sourceProgress,
            [sourceId]: { currentDb: null, checkedDbs: [], started: true },
          },
          cancelledSourceIds: nextCancelled,
          priorResultsByPdf: {
            ...state.priorResultsByPdf,
            [pdfId]: pdfPriorSnapshot,
          },
          activeJobIdBySource: (() => {
            retireJobId(state.activeJobIdBySource[sourceId])
            return { ...state.activeJobIdBySource, [sourceId]: pendingJobId }
          })(),
        }
      })
      // Only send text the user actually edited. `undefined` used to become
      // "" here, and the backend then verified an empty string instead of
      // the stored source text.
      const edited = text !== undefined ? text.trim() : ''
      const response = await api.verifySource(pdfId, sourceId, edited.trim() ? edited : undefined)

      // Replace sentinel with real job_id before flushing queued WS events.
      // Do NOT overwrite activeJobIdByPdf[pdfId]: single-source reverify never
      // emits verify_pdf_done, so overwriting it would cause a concurrent
      // batch's verify_pdf_done to be rejected as stale.
      rawSet(state => {
        if (state.activeJobIdBySource[sourceId] !== pendingJobId) return state
        return {
          activeJobIdBySource: { ...state.activeJobIdBySource, [sourceId]: response.job_id },
        }
      })
      flushWsUpdates()
      startPolling([pdfId], response.job_id)
      return true
    } catch (e) {
      console.error('Failed to verify source:', e)
      if (pendingJobId) {
        set(state => {
          if (state.activeJobIdBySource[sourceId] !== pendingJobId) return state
          const nextPdfResults = { ...(state.resultsByPdf[pdfId] ?? {}) }
          const prevResult = rollback.resultsByPdf[pdfId]?.[sourceId]
          if (prevResult !== undefined) nextPdfResults[sourceId] = prevResult
          else delete nextPdfResults[sourceId]

          const sourceProgress = { ...state.sourceProgress }
          if (sourceId in rollback.sourceProgress) sourceProgress[sourceId] = rollback.sourceProgress[sourceId]
          else delete sourceProgress[sourceId]

          const cancelledSourceIds = new Set(state.cancelledSourceIds)
          if (rollback.cancelledSourceIds.has(sourceId)) cancelledSourceIds.add(sourceId)
          else cancelledSourceIds.delete(sourceId)

          const nextPdfPrior = { ...(state.priorResultsByPdf[pdfId] ?? {}) }
          const prevPrior = rollback.priorResultsByPdf[pdfId]?.[sourceId]
          if (prevPrior !== undefined) nextPdfPrior[sourceId] = prevPrior
          else delete nextPdfPrior[sourceId]

          const activeJobIdBySource = { ...state.activeJobIdBySource }
          if (sourceId in rollback.activeJobIdBySource) activeJobIdBySource[sourceId] = rollback.activeJobIdBySource[sourceId]
          else delete activeJobIdBySource[sourceId]

          return {
            resultsByPdf: { ...state.resultsByPdf, [pdfId]: nextPdfResults },
            sourceProgress,
            cancelledSourceIds,
            priorResultsByPdf: { ...state.priorResultsByPdf, [pdfId]: nextPdfPrior },
            activeJobIdBySource,
          }
        })
      }
      return false
    }
  },

  overrideStatus: async (pdfId, sourceId, status) => {
    // Apply optimistically FIRST so a late `verify_source_done` WS event
    // arriving between the API call and the set() can't clobber the user's
    // manual override. If the API call fails we roll back.
    let previousStatus: VerifyStatus | undefined
    set(state => {
      const prev = state.resultsByPdf[pdfId]?.[sourceId]
      if (!prev) return state
      previousStatus = prev.status
      return {
        resultsByPdf: {
          ...state.resultsByPdf,
          [pdfId]: {
            ...state.resultsByPdf[pdfId],
            [sourceId]: { ...prev, status },
          },
        },
      }
    })
    try {
      await api.overrideStatus(pdfId, sourceId, status)
    } catch (e) {
      console.error('Failed to override status:', e)
      if (previousStatus !== undefined) {
        set(state => {
          const prev = state.resultsByPdf[pdfId]?.[sourceId]
          if (!prev) return state
          return {
            resultsByPdf: {
              ...state.resultsByPdf,
              [pdfId]: {
                ...state.resultsByPdf[pdfId],
                [sourceId]: { ...prev, status: previousStatus! },
              },
            },
          }
        })
      }
    }
  },

  toggleTag: async (pdfId, sourceId, tag) => {
    const current = useVerificationStore.getState().resultsByPdf[pdfId]?.[sourceId]
    if (!current) return
    const wasOn = effectiveTagOn(current, tag)
    const next = !wasOn
    const prevOverrides = current.tag_overrides ?? {}
    const prevDecisionOverride = current.decision_tag_override ?? null
    const newOverrides = { ...prevOverrides, [tag]: next }

    set(state => {
      const prev = state.resultsByPdf[pdfId]?.[sourceId]
      if (!prev) return state
      return {
        resultsByPdf: {
          ...state.resultsByPdf,
          [pdfId]: {
            ...state.resultsByPdf[pdfId],
            [sourceId]: {
              ...prev,
              tag_overrides: newOverrides,
              decision_tag_override: null,
            },
          },
        },
      }
    })

    try {
      await api.setTagOverride(pdfId, sourceId, tag, next)
    } catch (e) {
      console.error('Failed to toggle tag:', e)
      set(state => {
        const prev = state.resultsByPdf[pdfId]?.[sourceId]
        if (!prev) return state
        return {
          resultsByPdf: {
            ...state.resultsByPdf,
            [pdfId]: {
              ...state.resultsByPdf[pdfId],
              [sourceId]: {
                ...prev,
                tag_overrides: prevOverrides,
                decision_tag_override: prevDecisionOverride,
              },
            },
          },
        }
      })
    }
  },

  cycleDecisionTag: async (pdfId, sourceId) => {
    const CYCLE: Record<DecisionTag, DecisionTag> = {
      citation: 'valid',
      valid: 'fabricated',
      fabricated: 'citation',
    }
    const current = useVerificationStore.getState().resultsByPdf[pdfId]?.[sourceId]
    if (!current) return
    await get().setDecisionTag(pdfId, sourceId, CYCLE[effectiveDecisionTag(current)])
  },

  setDecisionTag: async (pdfId, sourceId, next) => {
    const current = useVerificationStore.getState().resultsByPdf[pdfId]?.[sourceId]
    if (!current) return
    if (effectiveDecisionTag(current) === next) return
    const prevOverride = current.decision_tag_override ?? null

    set(state => {
      const prev = state.resultsByPdf[pdfId]?.[sourceId]
      if (!prev) return state
      return {
        resultsByPdf: {
          ...state.resultsByPdf,
          [pdfId]: {
            ...state.resultsByPdf[pdfId],
            [sourceId]: { ...prev, decision_tag_override: next },
          },
        },
      }
    })

    try {
      await api.setDecisionOverride(pdfId, sourceId, next)
    } catch (e) {
      console.error('Failed to set decision tag:', e)
      set(state => {
        const prev = state.resultsByPdf[pdfId]?.[sourceId]
        if (!prev) return state
        return {
          resultsByPdf: {
            ...state.resultsByPdf,
            [pdfId]: {
              ...state.resultsByPdf[pdfId],
              [sourceId]: { ...prev, decision_tag_override: prevOverride },
            },
          },
        }
      })
    }
  },

  cancelAll: async () => {
    stopPolling()
    set(state => {
      const newResults = { ...state.resultsByPdf }
      const newSummaries = { ...state.summaries }
      const newProgress = { ...state.sourceProgress }
      const newPriorResults = { ...state.priorResultsByPdf }
      const nextCancelled = new Set(state.cancelledSourceIds)
      for (const pdfId of Object.keys(newResults)) {
        const pdfResults = { ...newResults[pdfId] }
        const pdfPriorSnapshot = { ...(state.priorResultsByPdf[pdfId] ?? {}) }
        let changed = false
        for (const sourceId of Object.keys(pdfResults)) {
          if (pdfResults[sourceId].status === 'in_progress') {
            const snapshot = pdfPriorSnapshot[sourceId]
            if (snapshot) {
              pdfResults[sourceId] = snapshot
              delete pdfPriorSnapshot[sourceId]
            } else {
              // First-time verify cancelled before this source produced any
              // result — drop the optimistic in_progress entry entirely so
              // the row reads as unverified, matching the disk state on
              // restart (the orchestrator never persisted an entry because
              // _verify_source never ran far enough). The previous 'low'
              // fallback rendered as low/fabricated due to the missing
              // decision_tag, which mis-represented sources the user
              // explicitly cancelled before they ever started.
              delete pdfResults[sourceId]
            }
            newProgress[sourceId] = { currentDb: null, checkedDbs: newProgress[sourceId]?.checkedDbs ?? [] }
            nextCancelled.add(sourceId)
            changed = true
          }
        }
        if (changed) {
          newResults[pdfId] = pdfResults
          newPriorResults[pdfId] = pdfPriorSnapshot
          let high = 0, medium = 0, low = 0
          for (const r of Object.values(pdfResults)) {
            if (r.status === 'high') high++
            else if (r.status === 'medium') medium++
            else if (r.status === 'low') low++
          }
          newSummaries[pdfId] = { pdf_id: pdfId, high, medium, low, in_progress: 0, total: Object.keys(pdfResults).length, completed: true }
        }
      }
      return {
        resultsByPdf: newResults,
        summaries: newSummaries,
        sourceProgress: newProgress,
        cancelledSourceIds: nextCancelled,
        priorResultsByPdf: newPriorResults,
      }
    })
    try { await api.cancelVerification() } catch (e) { console.error('Failed to cancel:', e) }
  },

  cancelPdf: async (pdfId) => {
    set(state => {
      const pdfResults = { ...(state.resultsByPdf[pdfId] ?? {}) }
      const pdfPriorSnapshot = { ...(state.priorResultsByPdf[pdfId] ?? {}) }
      const newProgress = { ...state.sourceProgress }
      const nextCancelled = new Set(state.cancelledSourceIds)
      let changed = false
      // Cancel every source belonging to this PDF, not only the ones that
      // are currently marked in_progress — a source whose `verify_started`
      // event has not yet arrived on the client side would otherwise still
      // flip to in_progress after the user hit Stop.
      const allSourceIds = state.sourceOrder[pdfId] ?? Object.keys(pdfResults)
      for (const sourceId of allSourceIds) {
        nextCancelled.add(sourceId)
        if (pdfResults[sourceId]?.status === 'in_progress') {
          // Restore the pre-rerun snapshot when one exists so the row colour
          // and decision tag match what they looked like before the re-run.
          // For first-time verifies (no snapshot) drop the optimistic entry
          // entirely so the row reads as unverified — see the matching
          // comment in cancelAll for why we no longer fall back to 'low'.
          const snapshot = pdfPriorSnapshot[sourceId]
          if (snapshot) {
            pdfResults[sourceId] = snapshot
            delete pdfPriorSnapshot[sourceId]
          } else {
            delete pdfResults[sourceId]
          }
          newProgress[sourceId] = { currentDb: null, checkedDbs: newProgress[sourceId]?.checkedDbs ?? [] }
          changed = true
        }
      }
      if (!changed) {
        return { cancelledSourceIds: nextCancelled }
      }
      let high = 0, medium = 0, low = 0
      for (const r of Object.values(pdfResults)) {
        if (r.status === 'high') high++
        else if (r.status === 'medium') medium++
        else if (r.status === 'low') low++
      }
      const newResults = { ...state.resultsByPdf, [pdfId]: pdfResults }
      const newSummaries = { ...state.summaries, [pdfId]: { pdf_id: pdfId, high, medium, low, in_progress: 0, total: Object.keys(pdfResults).length, completed: true } }
      // Stop polling if no more in-progress across all PDFs
      const anyStillRunning = Object.entries(newResults).some(([id, res]) =>
        id !== pdfId && Object.values(res).some(r => r.status === 'in_progress')
      )
      if (!anyStillRunning) stopPolling()
      return {
        resultsByPdf: newResults,
        summaries: newSummaries,
        sourceProgress: newProgress,
        cancelledSourceIds: nextCancelled,
        priorResultsByPdf: { ...state.priorResultsByPdf, [pdfId]: pdfPriorSnapshot },
      }
    })
    try { await api.cancelPdfVerification(pdfId) } catch (e) { console.error('Failed to cancel PDF:', e) }
  },

  cancelSource: async (sourceId) => {
    set(state => {
      const newResults = { ...state.resultsByPdf }
      const newSummaries = { ...state.summaries }
      const newProgress = { ...state.sourceProgress }
      const nextCancelled = new Set(state.cancelledSourceIds)
      nextCancelled.add(sourceId)
      let targetPdfId: string | null = null
      let nextPriorResults = state.priorResultsByPdf
      for (const pdfId of Object.keys(newResults)) {
        const pdfResults = newResults[pdfId]
        if (pdfResults[sourceId]?.status === 'in_progress') {
          // Restore from snapshot when available; otherwise drop the
          // optimistic entry entirely so the row reads as unverified
          // (see cancelAll comment for the rationale).
          const snapshot = state.priorResultsByPdf[pdfId]?.[sourceId]
          if (snapshot) {
            newResults[pdfId] = { ...pdfResults, [sourceId]: snapshot }
            const pdfPriorSnapshot = { ...(state.priorResultsByPdf[pdfId] ?? {}) }
            delete pdfPriorSnapshot[sourceId]
            nextPriorResults = { ...state.priorResultsByPdf, [pdfId]: pdfPriorSnapshot }
          } else {
            const { [sourceId]: _dropped, ...rest } = pdfResults
            newResults[pdfId] = rest
          }
          newProgress[sourceId] = { currentDb: null, checkedDbs: newProgress[sourceId]?.checkedDbs ?? [] }
          targetPdfId = pdfId
          break
        }
      }
      if (!targetPdfId) return { cancelledSourceIds: nextCancelled }
      let high = 0, medium = 0, low = 0
      for (const r of Object.values(newResults[targetPdfId])) {
        if (r.status === 'high') high++
        else if (r.status === 'medium') medium++
        else if (r.status === 'low') low++
      }
      newSummaries[targetPdfId] = { pdf_id: targetPdfId, high, medium, low, in_progress: Object.values(newResults[targetPdfId]).filter(r => r.status === 'in_progress').length, total: Object.keys(newResults[targetPdfId]).length, completed: Object.values(newResults[targetPdfId]).every(r => r.status !== 'in_progress') }
      const anyStillRunning = Object.values(newResults).some(res =>
        Object.values(res).some(r => r.status === 'in_progress')
      )
      if (!anyStillRunning) stopPolling()
      return {
        resultsByPdf: newResults,
        summaries: newSummaries,
        sourceProgress: newProgress,
        cancelledSourceIds: nextCancelled,
        priorResultsByPdf: nextPriorResults,
      }
    })
    try { await api.cancelSourceVerification(sourceId) } catch (e) { console.error('Failed to cancel source:', e) }
  },

  loadResults: async (pdfId) => {
    // If a verification is in flight for this PDF, skip the cache load — the
    // live store (websocket events + optimistic in_progress entries from
    // startVerification) is the source of truth, and the backend cache can
    // only lag it. Without this skip, switching PDFs and switching back
    // mid-run would clobber live in_progress entries with a stale snapshot.
    if (get().summaries[pdfId]?.completed === false) return
    try {
      const response = await api.verifyResults(pdfId)
      // `in_progress` is a live-only state — by the time we're hydrating from
      // cache, no verification is actually running for these sources. Any
      // `in_progress` here is residue from a previous session that didn't
      // finish (force-quit / crash). Drop them so they fall back to the
      // "never searched" gray state, leaving the PDF as cleanly "partially
      // ran" rather than fake-pinned to running.
      const results: Record<string, VerificationResult> = {}
      for (const [sourceId, r] of Object.entries(response.results)) {
        if (r.status !== 'in_progress') results[sourceId] = r
      }
      const count = Object.keys(results).length
      if (count > 0) {
        console.log('%c[Loaded Verify Cache] %s (%d sources)', 'color: #60a5fa; font-weight: bold', pdfId, count)
        let high = 0, medium = 0, low = 0
        for (const r of Object.values(results)) {
          if (r.status === 'high') high++
          else if (r.status === 'medium') medium++
          else if (r.status === 'low') low++
        }
        set(state => {
          // Re-check after the await in case verification started while the
          // cache GET was in flight.
          if (state.summaries[pdfId]?.completed === false) return state
          return {
            resultsByPdf: { ...state.resultsByPdf, [pdfId]: results },
            summaries: {
              ...state.summaries,
              [pdfId]: {
                pdf_id: pdfId,
                high, medium, low,
                in_progress: 0,
                total: count,
                completed: true,
              },
            },
          }
        })
      } else {
        set(state => {
          if (state.summaries[pdfId]?.completed === false) return state
          return {
            resultsByPdf: { ...state.resultsByPdf, [pdfId]: results },
          }
        })
      }
    } catch (e) {
      console.error('Failed to load results:', e)
    }
  },
  }
})

// Drop WS events whose `job_id` doesn't match the active run for this
// source/PDF — closes the cancel-then-reverify race where a late
// `verify_source_done` from the cancelled run would otherwise clobber the
// new run's optimistic state. Events without a `job_id` (manual overrides,
// score_scholar follow-ups, etc.) are always accepted.
// --- WebSocket update batching ------------------------------------------------
//
// A run emits sources × databases events. Applying each with its own
// setState copied the PDF's whole results map (and the progress map) per
// event, recounted the PDF per finished source, and re-rendered every
// subscriber each time. The high-frequency events are now queued and applied
// together once per frame: each map is copied once per batch, and a PDF's
// counts are recomputed once per batch. Anything else that writes the store
// (actions, other events, polling) flushes the queue first, so ordering is
// unchanged; readers see the updates at most one frame later.

class WsDraft {
  private results: Record<string, Record<string, VerificationResult>> | null = null
  private copiedPdfs = new Set<string>()
  private prior: Record<string, Record<string, VerificationResult>> | null = null
  private copiedPrior = new Set<string>()
  private progressMap: Record<string, SourceVerifyProgress> | null = null
  readonly recount = new Set<string>()

  constructor(readonly state: VerificationState) {}

  readPdf(pdfId: string): Record<string, VerificationResult> | undefined {
    return (this.results ?? this.state.resultsByPdf)[pdfId]
  }

  /** Writable copy of one PDF's results (copied once per batch). */
  pdf(pdfId: string): Record<string, VerificationResult> {
    if (!this.results) this.results = { ...this.state.resultsByPdf }
    if (!this.copiedPdfs.has(pdfId)) {
      this.results[pdfId] = { ...(this.results[pdfId] ?? {}) }
      this.copiedPdfs.add(pdfId)
    }
    return this.results[pdfId]
  }

  readPrior(pdfId: string): Record<string, VerificationResult> | undefined {
    return (this.prior ?? this.state.priorResultsByPdf)[pdfId]
  }

  priorPdf(pdfId: string): Record<string, VerificationResult> {
    if (!this.prior) this.prior = { ...this.state.priorResultsByPdf }
    if (!this.copiedPrior.has(pdfId)) {
      this.prior[pdfId] = { ...(this.prior[pdfId] ?? {}) }
      this.copiedPrior.add(pdfId)
    }
    return this.prior[pdfId]
  }

  /** Writable copy of the per-source progress map (copied once per batch). */
  progress(): Record<string, SourceVerifyProgress> {
    if (!this.progressMap) this.progressMap = { ...this.state.sourceProgress }
    return this.progressMap
  }

  patch(): Partial<VerificationState> | null {
    const out: Partial<VerificationState> = {}
    if (this.results) out.resultsByPdf = this.results
    if (this.prior) out.priorResultsByPdf = this.prior
    if (this.progressMap) out.sourceProgress = this.progressMap
    if (this.recount.size > 0 && this.results) {
      const summaries = { ...this.state.summaries }
      for (const pdfId of this.recount) {
        const pdfResults = this.results[pdfId] ?? {}
        let high = 0, medium = 0, low = 0, inProgress = 0
        for (const r of Object.values(pdfResults)) {
          if (r.status === 'high') high++
          else if (r.status === 'medium') medium++
          else if (r.status === 'low') low++
          else if (r.status === 'in_progress') inProgress++
        }
        const prevSummary = summaries[pdfId]
        const total = prevSummary?.total && prevSummary.total > 0
          ? prevSummary.total
          : Object.keys(pdfResults).length
        summaries[pdfId] = {
          pdf_id: pdfId,
          high,
          medium,
          low,
          in_progress: inProgress,
          total,
          completed: inProgress === 0 && (prevSummary?.completed ?? false),
        }
      }
      out.summaries = summaries
    }
    return Object.keys(out).length > 0 ? out : null
  }
}

type WsUpdate = (draft: WsDraft) => void
let wsQueue: WsUpdate[] = []
let wsFlushScheduled = false
let wsFlushRaf: number | null = null
let wsFlushTimer: ReturnType<typeof setTimeout> | null = null

function queueWsUpdate(update: WsUpdate): void {
  wsQueue.push(update)
  if (wsFlushScheduled) return
  wsFlushScheduled = true
  // requestAnimationFrame pauses while the window is hidden or minimized;
  // the timeout keeps the store current there too. Whichever fires first
  // flushes and cancels the other so stale timers never accumulate.
  wsFlushRaf = requestAnimationFrame(flushWsUpdates)
  wsFlushTimer = setTimeout(flushWsUpdates, 100)
}

export function flushWsUpdates(): void {
  wsFlushScheduled = false
  if (wsFlushRaf !== null) {
    cancelAnimationFrame(wsFlushRaf)
    wsFlushRaf = null
  }
  if (wsFlushTimer !== null) {
    clearTimeout(wsFlushTimer)
    wsFlushTimer = null
  }
  if (wsQueue.length === 0) return
  const queue = wsQueue
  wsQueue = []
  rawStoreSetState(state => {
    const draft = new WsDraft(state)
    for (const update of queue) update(draft)
    return draft.patch() ?? state
  })
}

// Direct setState calls (other stores, components, polling) flush too.
const rawStoreSetState = useVerificationStore.setState
useVerificationStore.setState = ((...args: Parameters<typeof rawStoreSetState>) => {
  flushWsUpdates()
  ;(rawStoreSetState as (...a: Parameters<typeof rawStoreSetState>) => void)(...args)
}) as typeof rawStoreSetState

function isStaleIn(state: VerificationState, data: Record<string, unknown>, sourceId: string): boolean {
  const jobId = typeof data.job_id === 'string' ? data.job_id : ''
  if (!jobId) return false
  if (retiredJobIds.has(jobId)) return true
  const active = state.activeJobIdBySource[sourceId]
  return Boolean(active && !active.startsWith('pending-') && active !== jobId)
}

function isStaleSourceEvent(data: Record<string, unknown>, sourceId: string): boolean {
  const jobId = typeof data.job_id === 'string' ? data.job_id : ''
  if (!jobId) return false
  if (retiredJobIds.has(jobId)) return true
  const active = useVerificationStore.getState().activeJobIdBySource[sourceId]
  return Boolean(active && !active.startsWith('pending-') && active !== jobId)
}

function isStalePdfEvent(data: Record<string, unknown>, pdfId: string): boolean {
  const jobId = typeof data.job_id === 'string' ? data.job_id : ''
  if (!jobId) return false
  if (retiredJobIds.has(jobId)) return true
  const active = useVerificationStore.getState().activeJobIdByPdf[pdfId]
  return Boolean(active && !active.startsWith('pending-') && active !== jobId)
}

export function initVerificationListeners(): () => void {
  const unsubs = [
    // Track WebSocket health for the polling cadence, and re-sync right after
    // a reconnect: events sent while it was down are lost.
    wsClient.on('ws:connected', () => {
      wsConnected = true
      pollNow()
    }),
    wsClient.on('ws:disconnected', () => {
      wsConnected = false
      for (const current of activePollers.values()) {
        schedulePoll(current, POLL_INTERVAL_MS)
      }
    }),

    wsClient.on('verify_started', (data) => {
      const sourceId = data.source_id as string
      const pdfId = data.pdf_id as string

      queueWsUpdate(d => {
        // Drop events from a superseded run, and late events for sources the
        // user has already cancelled: the backend task may still broadcast
        // verify_started before the cancel reaches it, and we must not reset
        // a cancelled source back to in_progress.
        if (isStaleIn(d.state, data, sourceId) || d.state.cancelledSourceIds.has(sourceId)) return
        const results = d.pdf(pdfId)
        const prev = results[sourceId]
        results[sourceId] = prev
          ? {
              ...prev,
              source_id: sourceId,
              status: 'in_progress' as VerifyStatus,
              all_results: [],
              databases_searched: [],
            }
          : {
              source_id: sourceId,
              status: 'in_progress' as VerifyStatus,
              problem_tags: [],
              url_liveness: {},
              all_results: [],
              databases_searched: [],
            }
        d.progress()[sourceId] = { currentDb: null, checkedDbs: [], started: true }
      })
    }),

    wsClient.on('verify_db_checking', (data) => {
      const sourceId = data.source_id as string
      const db = data.database as string

      queueWsUpdate(d => {
        // Skip stale and late events for cancelled sources.
        if (isStaleIn(d.state, data, sourceId) || d.state.cancelledSourceIds.has(sourceId)) return
        const progress = d.progress()
        progress[sourceId] = {
          ...(progress[sourceId] ?? { currentDb: null, checkedDbs: [] }),
          currentDb: db,
          started: true,
        }
      })
    }),

    wsClient.on('verify_db_checked', (data) => {
      const pdfId = data.pdf_id as string
      const sourceId = data.source_id as string
      const dbName = data.database as string
      const dbStatus = (data.db_status as DbCheckStatus) || (data.found ? 'high' : 'low')
      const newEntry: DbCheckEntry = {
        name: dbName,
        status: dbStatus,
        searchUrl: (data.search_url as string)
          ?? ((data.match as Record<string, unknown> | undefined)?.search_url as string | undefined)
          ?? '',
        errorMessage: (data.error_message as string | undefined) ?? undefined,
      }

      queueWsUpdate(d => {
        // Skip stale and late events for cancelled sources.
        if (isStaleIn(d.state, data, sourceId) || d.state.cancelledSourceIds.has(sourceId)) return
        const prev = d.readPdf(pdfId)?.[sourceId]
        if (prev) {
          d.pdf(pdfId)[sourceId] = {
            ...prev,
            databases_searched: prev.databases_searched.includes(dbName)
              ? prev.databases_searched
              : [...prev.databases_searched, dbName],
            all_results: data.match
              ? [...prev.all_results.filter(m => m.database !== dbName), data.match as any]
              : prev.all_results,
          }
        }
        const progress = d.progress()
        progress[sourceId] = {
          currentDb: null,
          checkedDbs: upsertDbCheck(progress[sourceId]?.checkedDbs ?? [], newEntry),
          started: true,
        }
      })
    }),

    wsClient.on('verify_source_done', (data) => {
      const pdfId = data.pdf_id as string
      const sourceId = data.source_id as string

      queueWsUpdate(d => {
        // Drop late events from a superseded run (cancel-then-reverify race).
        // Events without a `job_id` (manual override / score_scholar) skip
        // this filter and are always applied.
        if (isStaleIn(d.state, data, sourceId)) return
        const progress = d.progress()

        // Cancel handlers already restored the correct UI state (snapshot for
        // re-runs; entry deleted for first-time verifies). The backend's late
        // verify_source_done from _finalize_result carries a partial-pass
        // scoring (typically low/fabricated) that is strictly worse, so ignore
        // it. Resolve the in-progress dot and bail. Don't remove sourceId from
        // cancelledSourceIds — startVerification / reverifySource
        // clear it themselves on the next run, and leaving it set means
        // subsequent late events for this run also drop.
        if (d.state.cancelledSourceIds.has(sourceId)) {
          progress[sourceId] = {
            currentDb: null,
            checkedDbs: progress[sourceId]?.checkedDbs ?? [],
          }
          return
        }

        const allResults = (data.all_results as any[]) ?? []
        const existing = d.readPdf(pdfId)?.[sourceId]
        d.pdf(pdfId)[sourceId] = {
          source_id: sourceId,
          status: data.status as VerifyStatus,
          problem_tags: (data.problem_tags as string[]) ?? [],
          decision_tag: (data.decision_tag as DecisionTag | undefined),
          decision_tag_override:
            (data.decision_tag_override as DecisionTag | null | undefined) ?? null,
          tag_overrides: (data.tag_overrides as Record<string, boolean> | undefined)
            ?? existing?.tag_overrides
            ?? {},
          url_liveness: (data.url_liveness as Record<string, boolean>) ?? {},
          best_match: data.best_match as any,
          all_results: allResults,
          databases_searched: (data.databases_searched as string[] | undefined)
            ?? existing?.databases_searched
            ?? [],
          scholar_url: (data.scholar_url as string | undefined) || existing?.scholar_url,
          google_url: (data.google_url as string | undefined) || existing?.google_url,
        }
        // The source completed in the new run — its fresh result is now
        // authoritative, so the pre-rerun snapshot is no longer needed.
        if (d.readPrior(pdfId)?.[sourceId]) delete d.priorPdf(pdfId)[sourceId]

        progress[sourceId] = {
          currentDb: null,
          checkedDbs: reconcileCheckedDbsWithResults(
            progress[sourceId]?.checkedDbs ?? [],
            allResults,
          ),
        }
        d.recount.add(pdfId)
      })
    }),

    // Verification of one source crashed in the backend (bug or unexpected
    // data). The backend restored the source's previous result (or none, for
    // a first run) instead of recording a bogus Low/"fabricated" verdict;
    // mirror that here and surface the error.
    wsClient.on('verify_source_failed', (data) => {
      flushWsUpdates()
      const pdfId = data.pdf_id as string
      const sourceId = data.source_id as string
      if (isStaleSourceEvent(data, sourceId)) return
      if (useVerificationStore.getState().cancelledSourceIds.has(sourceId)) return

      const restored = (data.restored as VerificationResult | null) ?? null
      useVerificationStore.setState(state => {
        const { [sourceId]: _dropped, ...rest } = state.resultsByPdf[pdfId] ?? {}
        const updatedPdfResults: Record<string, VerificationResult> = restored
          ? { ...rest, [sourceId]: restored }
          : rest
        const pdfPriorSnapshot = state.priorResultsByPdf[pdfId]
        let nextPriorResults = state.priorResultsByPdf
        if (pdfPriorSnapshot && sourceId in pdfPriorSnapshot) {
          const { [sourceId]: _snap, ...snapRest } = pdfPriorSnapshot
          nextPriorResults = { ...state.priorResultsByPdf, [pdfId]: snapRest }
        }
        let high = 0, medium = 0, low = 0, inProgress = 0
        for (const r of Object.values(updatedPdfResults)) {
          if (r.status === 'high') high++
          else if (r.status === 'medium') medium++
          else if (r.status === 'low') low++
          else if (r.status === 'in_progress') inProgress++
        }
        const prevSummary = state.summaries[pdfId]
        return {
          resultsByPdf: { ...state.resultsByPdf, [pdfId]: updatedPdfResults },
          sourceProgress: {
            ...state.sourceProgress,
            [sourceId]: { currentDb: null, checkedDbs: state.sourceProgress[sourceId]?.checkedDbs ?? [] },
          },
          summaries: {
            ...state.summaries,
            [pdfId]: {
              pdf_id: pdfId,
              high,
              medium,
              low,
              in_progress: inProgress,
              total: prevSummary?.total ?? Object.keys(updatedPdfResults).length,
              completed: inProgress === 0 && (prevSummary?.completed ?? false),
            },
          },
          priorResultsByPdf: nextPriorResults,
          lastSourceFailure: {
            pdfId,
            sourceId,
            message: String(data.error ?? ''),
            seq: (state.lastSourceFailure?.seq ?? 0) + 1,
          },
        }
      })
    }),

    wsClient.on('verify_pdf_done', (data) => {
      flushWsUpdates()
      const pdfId = data.pdf_id as string

      if (isStalePdfEvent(data, pdfId)) return

      const high = (data.high as number | undefined) ?? 0
      const medium = (data.medium as number | undefined) ?? 0
      const low = (data.low as number | undefined) ?? 0
      const localInProgress = Object.values(
        useVerificationStore.getState().resultsByPdf[pdfId] ?? {},
      ).filter(result => result.status === 'in_progress').length

      useVerificationStore.setState(state => ({
        summaries: {
          ...state.summaries,
          [pdfId]: {
            pdf_id: pdfId,
            high,
            medium,
            low,
            in_progress: localInProgress,
            total: Math.max(high + medium + low, Object.keys(state.resultsByPdf[pdfId] ?? {}).length),
            completed: localInProgress === 0,
          },
        },
      }))

      if (localInProgress > 0) {
        // The PDF-level event can arrive even when an individual source event
        // was dropped during a WebSocket reconnect. Pull the authoritative
        // rows before completing the PDF so no card is stranded as running.
        void api.verifyResults(pdfId).then(response => {
          if (isStalePdfEvent(data, pdfId)) return
          const results = response.results
          const stillInProgress = Object.values(results)
            .filter(result => result.status === 'in_progress').length
          useVerificationStore.setState(state => ({
            resultsByPdf: { ...state.resultsByPdf, [pdfId]: results },
            summaries: {
              ...state.summaries,
              [pdfId]: {
                pdf_id: pdfId,
                high: Object.values(results).filter(r => r.status === 'high').length,
                medium: Object.values(results).filter(r => r.status === 'medium').length,
                low: Object.values(results).filter(r => r.status === 'low').length,
                in_progress: stillInProgress,
                total: Object.keys(results).length,
                completed: stillInProgress === 0,
              },
            },
          }))

          pruneReconciledPollers()
        }).catch(error => {
          // Leave polling active; its next tick will retry reconciliation.
          console.error(`[Verify] Failed to reconcile completed PDF ${pdfId}:`, error)
        })
      } else {
        pruneReconciledPollers()
      }

    }),

    wsClient.on('verify_pdf_updated', (data) => {
      flushWsUpdates()
      const pdfId = data.pdf_id as string
      if (isStalePdfEvent(data, pdfId)) return
      useVerificationStore.setState(state => {
        if (!state.summaries[pdfId]) return state
        const high = (data.high as number | undefined) ?? state.summaries[pdfId].high
        const medium = (data.medium as number | undefined) ?? state.summaries[pdfId].medium
        const low = (data.low as number | undefined) ?? state.summaries[pdfId].low
        const inProgress = state.summaries[pdfId].in_progress
        return {
          summaries: {
            ...state.summaries,
            [pdfId]: {
              ...state.summaries[pdfId],
              high,
              medium,
              low,
              total: high + medium + low + inProgress,
            },
          },
        }
      })

    }),
  ]

  return () => {
    unsubs.forEach(fn => fn())
    stopPolling()
  }
}

function pruneReconciledPollers(): void {
  if (activePollers.size === 0) return
  const state = useVerificationStore.getState()
  for (const [jobId, poller] of Array.from(activePollers.entries())) {
    const allReconciled = poller.pdfIds.every(id =>
      state.summaries[id]?.completed
      && Object.values(state.resultsByPdf[id] ?? {})
        .every(result => result.status !== 'in_progress')
    )
    if (allReconciled) stopPolling(jobId)
  }
}

export function clearVerificationForPdf(pdfId: string): void {
  for (const [jobId, poller] of Array.from(activePollers.entries())) {
    poller.pdfIds = poller.pdfIds.filter(id => id !== pdfId)
    if (poller.pdfIds.length === 0) {
      stopPolling(jobId)
    }
  }

  useVerificationStore.setState(state => {
    const sourceIds = state.sourceOrder[pdfId] ?? []

    const resultsByPdf = { ...state.resultsByPdf }
    const priorResultsByPdf = { ...state.priorResultsByPdf }
    const summaries = { ...state.summaries }
    const sourceOrder = { ...state.sourceOrder }
    const sourceProgress = { ...state.sourceProgress }
    const verifyTexts = { ...state.verifyTexts }
    const sourceOriginalTexts = { ...state.sourceOriginalTexts }
    const enabledSources = { ...state.enabledSources }
    const activeJobIdByPdf = { ...state.activeJobIdByPdf }
    const activeJobIdBySource = { ...state.activeJobIdBySource }
    const cancelledSourceIds = new Set(state.cancelledSourceIds)

    delete resultsByPdf[pdfId]
    delete priorResultsByPdf[pdfId]
    delete summaries[pdfId]
    delete sourceOrder[pdfId]
    delete activeJobIdByPdf[pdfId]

    for (const sourceId of sourceIds) {
      delete sourceProgress[sourceId]
      delete verifyTexts[sourceId]
      delete sourceOriginalTexts[sourceId]
      delete enabledSources[sourceId]
      delete activeJobIdBySource[sourceId]
      cancelledSourceIds.delete(sourceId)
    }

    const pdfOrder = state.pdfOrder.filter(id => id !== pdfId)
    const shouldClearSelection =
      state.selectedSourceId !== null && sourceIds.includes(state.selectedSourceId)

    return {
      resultsByPdf,
      priorResultsByPdf,
      summaries,
      sourceOrder,
      sourceProgress,
      verifyTexts,
      sourceOriginalTexts,
      enabledSources,
      activeJobIdByPdf,
      activeJobIdBySource,
      cancelledSourceIds,
      pdfOrder,
      selectedSourceId: shouldClearSelection ? null : state.selectedSourceId,
    }
  })
}
