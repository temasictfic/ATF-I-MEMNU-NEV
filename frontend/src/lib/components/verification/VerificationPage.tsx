import { useState, useMemo, useEffect, useLayoutEffect, useRef, useCallback } from 'react'
import { useTranslation } from 'react-i18next'
import { usePdfStore } from '../../stores/pdf-store'
import { useSourcesStore, loadSources as loadSourcesFn } from '../../stores/sources-store'
import { useVerificationStore } from '../../stores/verification-store'
import { useShallow } from 'zustand/react/shallow'
import { hasSettledDecisions, selectPdfOverview } from './pdf-overview'
import { useSettingsStore } from '../../stores/settings-store'
import { useScholarScanStore } from '../../stores/scholar-scan-store'
import { scholarScanner, PROBE_PAGE_STATE_SCRIPT, buildSearchUrl } from '../../services/scholar-scanner'
import type { ScholarPageProbeResult } from '../../services/scholar-scanner'
import { isScholarHostUrl } from '../../services/scholar-helpers'
import type { VerificationResult } from '../../api/types'
import { api } from '../../api/rest-client'
import { effectiveDecisionTag, shouldVerifyNonValid } from '../../verification/tagState'
import {
  buildExclusionConfig,
  computeExclusion,
  getBulkEnableTransition,
  normalizeExclusionCacheKey,
} from '../../verification/exclusion'
import { getMuafReasons } from '../../verification/muaf-reasons'
import { sanitizeSourceText, sanitizeSourceTextForSearch } from '../../utils/source-text'
import { sortDatabasesForAutoOrder } from '../../utils/database-order'
import { buildDefaultSavePath } from '../../utils/path'
import { STATUS_HEX, DECISION_HEX } from '../../constants/colors'
import {
  BROWSER_ZOOM_STEP,
  MAX_BROWSER_ZOOM,
  MIN_BROWSER_ZOOM,
  PARSE_FIELD_DEBOUNCE_MS,
  VERIFY_TOAST_DURATION_MS,
} from '../../constants/timings'
import styles from './VerificationPage.module.css'
import { hostAPI } from '../../host/bridge'
import { problemTagLabel } from './problem-tags'
import { type SourceCardActions } from './SourceCard'
import { VirtualizedSourceList } from './VirtualizedSourceList'
import { ScholarOverlayPanel } from './ScholarOverlayPanel'
import { ScholarScanBanner } from './ScholarScanBanner'
import { VerificationDetailPanel } from './VerificationDetailPanel'

function googleSearchUrl(text: string): string {
  const cleaned = sanitizeSourceTextForSearch(text)
  return `https://www.google.com/search?q=${encodeURIComponent(cleaned)}`
}

function buildDbSearchUrl(db: string, text: string): string {
  const cleaned = sanitizeSourceTextForSearch(text)
  if (!cleaned) return ''
  const q = encodeURIComponent(cleaned)
  const qPlus = q.replace(/%20/g, '+')
  const urls: Record<string, string> = {
    'Crossref': `https://search.crossref.org/search/works?q=${qPlus}&from_ui=yes`,
    'OpenAlex': `https://openalex.org/works?search=${q}`,
    'arXiv': `https://arxiv.org/search/?query=${q}&searchtype=all`,
    'Semantic Scholar': `https://www.semanticscholar.org/search?q=${q}`,
    'Europe PMC': `https://europepmc.org/search?query=${q}`,
    'TRDizin': `https://search.trdizin.gov.tr/tr/yayin/ara?q=${q.replace(/%2C/gi, ',')}&order=relevance-DESC&page=1&limit=5`,
    'PubMed': `https://pubmed.ncbi.nlm.nih.gov/?term=${q}`,
    'OpenAIRE': `https://explore.openaire.eu/search/find?fv0=${q}&f0=q`,
    'Open Library': `https://openlibrary.org/search?q=${q}`,
    'BASE': `https://www.base-search.net/Search/Results?lookfor=${q}`,
    'Web of Science': `https://www.webofscience.com/wos/alldb/basic-search?q=${q}`,
    'Google Scholar': `https://scholar.google.com/scholar?q=${q}`,
  }
  return urls[db] ?? ''
}

const EMPTY_RESULTS: Record<string, VerificationResult> = {}

const statusOrder: Record<string, number> = { high: 0, medium: 1, low: 2, in_progress: 3, pending: 4 }
type CardSortMode = 'status' | 'ref' | 'enabled' | 'decision' | 'manual'

type SortableCard = {
  source: { id: string; ref_number?: number | null }
  result?: VerificationResult
  enabled: boolean
}

function sortSourceCards<T extends SortableCard>(cards: T[], key: CardSortMode, asc: boolean): T[] {
  if (key === 'manual') return [...cards]
  const list = [...cards]
  const dir = asc ? 1 : -1
  list.sort((a, b) => {
    if (key === 'status') {
      // Muaf cards always sink to the bottom regardless of asc/desc, since
      // their status is meaningless (no verification ran on them).
      if (a.enabled !== b.enabled) return a.enabled ? -1 : 1
      const ao = statusOrder[a.result?.status ?? 'pending'] ?? 4
      const bo = statusOrder[b.result?.status ?? 'pending'] ?? 4
      return dir * (ao - bo)
    }
    if (key === 'ref') {
      return dir * ((a.source.ref_number ?? 999) - (b.source.ref_number ?? 999))
    }
    if (key === 'decision') {
      // Same Muaf-sinks-to-bottom rule as the status sort.
      if (a.enabled !== b.enabled) return a.enabled ? -1 : 1
      const decisionOrder: Record<string, number> = { fabricated: 0, citation: 1, valid: 2 }
      const ao = decisionOrder[effectiveDecisionTag(a.result)] ?? 99
      const bo = decisionOrder[effectiveDecisionTag(b.result)] ?? 99
      return -dir * (ao - bo)
    }
    const ae = a.enabled ? 0 : 1
    const be = b.enabled ? 0 : 1
    return dir * (ae - be)
  })
  return list
}

export default function VerificationPage() {
  const { t } = useTranslation()
  const verifyCenterRef = useRef<HTMLElement | null>(null)
  const cardListRef = useRef<HTMLDivElement | null>(null)
  const allPdfs = usePdfStore(s => s.pdfs)
  const selectedPdfId = usePdfStore(s => s.selectedPdfId)
  const selectPdf = usePdfStore(s => s.selectPdf)

  const sourcesByPdf = useSourcesStore(s => s.sourcesByPdf)
  const configuredDatabases = useSettingsStore(s => s.settings.databases)
  const autoDatabaseOrder = useSettingsStore(s => s.settings.auto_database_order ?? true)
  const apiKeys = useSettingsStore(s => s.settings.api_keys)
  const politePoolEmail = useSettingsStore(s => s.settings.polite_pool_email)
  const strongMatchEnabled = useSettingsStore(s => s.settings.strong_match_enabled ?? true)
  const updateSetting = useSettingsStore(s => s.updateSetting)
  const enabledDatabases = useMemo(() => {
    const ordered = autoDatabaseOrder
      ? sortDatabasesForAutoOrder(configuredDatabases, apiKeys, politePoolEmail)
      : configuredDatabases
    return ordered.filter(db => db.enabled).map(db => db.name)
  }, [configuredDatabases, autoDatabaseOrder, apiKeys, politePoolEmail])
  const exclusionEntries = useSettingsStore(s => s.exclusionEntries)
  const appSettings = useSettingsStore(s => s.settings)
  const mlExclusionReady = useSettingsStore(s => s.mlExclusionReady)
  const mlExclusionLoading = useSettingsStore(s => s.mlExclusionLoading)
  const mlPredictions = useSettingsStore(s => s.mlPredictions)
  const mlInFlightKeys = useSettingsStore(s => s.mlInFlightKeys)
  const classifyExclusionTexts = useSettingsStore(s => s.classifyExclusionTexts)
  const exclusionConfig = useMemo(
    () => buildExclusionConfig(appSettings, mlExclusionReady),
    [appSettings, mlExclusionReady],
  )

  // Narrow subscriptions: whole-map selectors re-rendered the page on every
  // WebSocket event of every PDF. See pdf-overview.ts.
  const pdfOverview = useVerificationStore(
    useShallow(state => selectPdfOverview(state, sourcesByPdf, exclusionEntries, exclusionConfig, mlPredictions)),
  )
  // Coarse per-PDF summary state (only changes on start/finish, not per-source count ticks).
  const summaryStateByPdf = useVerificationStore(
    useShallow(s => {
      const out: Record<string, 'running' | 'partial' | 'completed'> = {}
      for (const [id, sum] of Object.entries(s.summaries)) {
        if (!sum) continue
        if (sum.in_progress > 0) out[id] = 'running'
        else if (sum.completed) out[id] = 'completed'
        else out[id] = 'partial'
      }
      return out
    }),
  )
  const selectedSourceId = useVerificationStore(s => s.selectedSourceId)
  const verifyTexts = useVerificationStore(s => s.verifyTexts)
  const sourceOriginalTexts = useVerificationStore(s => s.sourceOriginalTexts)
  const enabledSources = useVerificationStore(s => s.enabledSources)
  const sourceOrder = useVerificationStore(s => s.sourceOrder)
  const cardSortKey = useVerificationStore(s => s.cardSortKey)
  const cardSortAsc = useVerificationStore(s => s.cardSortAsc)
  const pdfSortKey = useVerificationStore(s => s.pdfSortKey)
  const pdfSortAsc = useVerificationStore(s => s.pdfSortAsc)
  const pdfOrder = useVerificationStore(s => s.pdfOrder)
  const verifyCutoffIndex = useVerificationStore(s => s.verifyCutoffIndex)
  const setVerifyCutoffIndex = useVerificationStore(s => s.setVerifyCutoffIndex)

  const muafReasons = useMemo(() => getMuafReasons(t), [t])

  const pdfs = useMemo(() => allPdfs.filter(p => p.status === 'approved'), [allPdfs])
  const effectivePdfId = useMemo(
    () => (selectedPdfId && pdfs.some(p => p.id === selectedPdfId) ? selectedPdfId : null),
    [selectedPdfId, pdfs],
  )
  const pdfResults = useVerificationStore(s => (effectivePdfId ? s.resultsByPdf[effectivePdfId] : undefined))
  const results = pdfResults ?? EMPTY_RESULTS
  const sources = useMemo(() => (effectivePdfId ? (sourcesByPdf[effectivePdfId] ?? []) : []), [sourcesByPdf, effectivePdfId])
  const currentResult = useMemo(() => (selectedSourceId ? results[selectedSourceId] : undefined), [results, selectedSourceId])
  const currentSource = useMemo(() => (selectedSourceId ? sources.find(s => s.id === selectedSourceId) : undefined), [sources, selectedSourceId])
  const cardRefs = useRef<Record<string, HTMLDivElement | null>>({})
  // When a status-changing action reorders the sorted list, this ref names the
  // card to keep visible so the user doesn't lose their place.
  const pendingScrollCardIdRef = useRef<string | null>(null)
  // Cross-PDF right-click jump: remembers the target source to select+scroll
  // after selectPdf swaps the card list.
  const pendingJumpRef = useRef<{ pdfId: string; sourceId: string } | null>(null)
  const currentSummary = useVerificationStore(s => (effectivePdfId ? s.summaries[effectivePdfId] : undefined))
  // Selected-PDF running state for the top export button. Summary completion
  // flips immediately on start, and the live results scan catches any PDF that
  // is already showing in_progress rows.
  const isVerificationRunning = effectivePdfId ? (pdfOverview[effectivePdfId]?.running ?? false) : false
  const orderedSourceIds = useMemo(() => (effectivePdfId ? (sourceOrder[effectivePdfId] ?? []) : []), [sourceOrder, effectivePdfId])

  // Sort-dropdown open state + click-outside wiring
  const [sortOpen, setSortOpen] = useState(false)
  const sortDropdownRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    if (!sortOpen) return
    const onDocClick = (e: MouseEvent) => {
      if (sortDropdownRef.current && !sortDropdownRef.current.contains(e.target as Node)) {
        setSortOpen(false)
      }
    }
    document.addEventListener('mousedown', onDocClick)
    return () => document.removeEventListener('mousedown', onDocClick)
  }, [sortOpen])

  // Verify-All split-button dropdown + click-outside wiring
  const [verifyAllMenuOpen, setVerifyAllMenuOpen] = useState(false)
  const verifyAllMenuRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    if (!verifyAllMenuOpen) return
    const onDocClick = (e: MouseEvent) => {
      if (verifyAllMenuRef.current && !verifyAllMenuRef.current.contains(e.target as Node)) {
        setVerifyAllMenuOpen(false)
      }
    }
    document.addEventListener('mousedown', onDocClick)
    return () => document.removeEventListener('mousedown', onDocClick)
  }, [verifyAllMenuOpen])

  // Toast for verification completion – only for actual runs, not cached loads
  const [verifyToast, setVerifyToast] = useState<string | null>(null)
  const verifyToastTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => {
    return () => {
      if (verifyToastTimerRef.current) clearTimeout(verifyToastTimerRef.current)
    }
  }, [])
  // PDFs whose verification run we kicked off in this session and are still
  // waiting to see complete. Adding a pdfId here arms the completion handler.
  const pendingVerifyPdfIdsRef = useRef<Set<string>>(new Set())
  // PDFs started via single-PDF verify (not Verify All) — auto-run GS when done
  const autoGsPdfIdsRef = useRef<Set<string>>(new Set())
  // PDFs verified via the "verify non-Valid" button. Like the
  // single-PDF path, their GS scan honours the auto-Scholar setting (an older
  // comment said "unconditionally"; see PORTING_REPORT.md).
  const forceGsPdfIdsRef = useRef<Set<string>>(new Set())
  // Single-source reverify runs awaiting completion to trigger a per-source GS scan.
  // Tracks whether the source has transitioned to `in_progress` so the effect
  // never fires prematurely on a stale settled status while reverifySource is
  // awaiting pre-flight work (e.g. classifyExclusionTexts).
  const pendingSingleSourceGsRef = useRef<Map<string, { pdfId: string; seenInProgress: boolean }>>(new Map())
  // Deferred toasts are keyed by PDF because Verify All can queue several
  // Scholar scans before the first one finishes.
  const deferredToastNamesRef = useRef<Map<string, string>>(new Map())
  // Sequential "Verify All" queue state
  const verifyAllQueueRef = useRef<string[]>([])
  const verifyAllCurrentRef = useRef<string | null>(null)
  const verifyAllActiveRef = useRef(false)
  // Invalidates queue continuations suspended in source/result loading when
  // the user stops a run or starts a replacement run.
  const verifyAllGenerationRef = useRef(0)
  const verifyAllModeRef = useRef<'all' | 'nonValid'>('all')
  const startingVerifyPdfIdsRef = useRef<Set<string>>(new Set())
  const [startingVerifyPdfIds, setStartingVerifyPdfIds] = useState<ReadonlySet<string>>(() => new Set())
  const pdfStartGenerationRef = useRef<Map<string, number>>(new Map())
  const startingReverifySourceIdsRef = useRef<Set<string>>(new Set())
  const [startingReverifySourceIds, setStartingReverifySourceIds] = useState<ReadonlySet<string>>(() => new Set())
  const [verifyAllActive, setVerifyAllActive] = useState(false)
  const [exportingReport, setExportingReport] = useState(false)

  const beginPdfStarting = useCallback((pdfId: string): number => {
    const gen = (pdfStartGenerationRef.current.get(pdfId) ?? 0) + 1
    pdfStartGenerationRef.current.set(pdfId, gen)
    startingVerifyPdfIdsRef.current.add(pdfId)
    setStartingVerifyPdfIds(prev => {
      if (prev.has(pdfId)) return prev
      const next = new Set(prev)
      next.add(pdfId)
      return next
    })
    return gen
  }, [])

  const isPdfStartCurrent = useCallback(
    (pdfId: string, gen: number) => pdfStartGenerationRef.current.get(pdfId) === gen,
    [],
  )

  const endPdfStarting = useCallback((pdfId: string, gen: number) => {
    if (pdfStartGenerationRef.current.get(pdfId) !== gen) return
    startingVerifyPdfIdsRef.current.delete(pdfId)
    setStartingVerifyPdfIds(prev => {
      if (!prev.has(pdfId)) return prev
      const next = new Set(prev)
      next.delete(pdfId)
      return next
    })
  }, [])

  const clearAllPdfStarting = useCallback(() => {
    for (const pdfId of startingVerifyPdfIdsRef.current) {
      pdfStartGenerationRef.current.set(pdfId, (pdfStartGenerationRef.current.get(pdfId) ?? 0) + 1)
    }
    startingVerifyPdfIdsRef.current.clear()
    setStartingVerifyPdfIds(prev => (prev.size === 0 ? prev : new Set()))
  }, [])

  const markSourceStarting = useCallback((sourceId: string) => {
    startingReverifySourceIdsRef.current.add(sourceId)
    setStartingReverifySourceIds(prev => {
      if (prev.has(sourceId)) return prev
      const next = new Set(prev)
      next.add(sourceId)
      return next
    })
  }, [])

  const unmarkSourceStarting = useCallback((sourceId: string) => {
    startingReverifySourceIdsRef.current.delete(sourceId)
    setStartingReverifySourceIds(prev => {
      if (!prev.has(sourceId)) return prev
      const next = new Set(prev)
      next.delete(sourceId)
      return next
    })
  }, [])
  // Delayed Scholar-scan starts (keyed by pdfId or sourceId). Tracked so a
  // Stop pressed inside the 500 ms delay also cancels the pending scan,
  // which previously still started.
  const scholarStartTimersRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map())
  const scheduleScholarStart = useCallback((key: string, start: () => void) => {
    const timers = scholarStartTimersRef.current
    const existing = timers.get(key)
    if (existing) clearTimeout(existing)
    timers.set(key, setTimeout(() => {
      timers.delete(key)
      start()
    }, 150))
  }, [])
  const cancelScheduledScholarStart = useCallback((key?: string) => {
    const timers = scholarStartTimersRef.current
    if (key === undefined) {
      timers.forEach(clearTimeout)
      timers.clear()
      return
    }
    const existing = timers.get(key)
    if (existing) clearTimeout(existing)
    timers.delete(key)
  }, [])
  useEffect(() => () => cancelScheduledScholarStart(), [cancelScheduledScholarStart])

  // Fire completion-time side effects (toast + auto Scholar scan) when a
  // pending verification run transitions to completed. We trigger off
  // `summary.completed` directly rather than an in_progress→0 edge because
  // `verify_source_done` and `verify_pdf_done` arrive in separate ticks,
  // and the edge is not observable in a single summaries snapshot.
  useEffect(() => {
    for (const pdfId of Array.from(pendingVerifyPdfIdsRef.current)) {
      if (summaryStateByPdf[pdfId] !== 'completed') continue
      pendingVerifyPdfIdsRef.current.delete(pdfId)

      const pdf = allPdfs.find(p => p.id === pdfId)
      const name = pdf?.name ?? 'PDF'

      let willRunScholar = false

      // A PDF can be in both sets; schedule its scan once (it used to be
      // scheduled twice). Both paths respect the auto-Scholar setting.
      const wantsAuto = autoGsPdfIdsRef.current.delete(pdfId)
      const wantsForce = forceGsPdfIdsRef.current.delete(pdfId)
      if (wantsAuto || wantsForce) {
        const autoGs = useSettingsStore.getState().settings.auto_scholar_after_verify ?? true
        if (autoGs) {
          willRunScholar = true
          scheduleScholarStart(pdfId, () => useScholarScanStore.getState().startScanForPdf(pdfId))
        }
      }

      if (willRunScholar) {
        // Defer this PDF's toast until its own Scholar scan finishes.
        deferredToastNamesRef.current.set(pdfId, name)
      } else {
        if (verifyToastTimerRef.current) clearTimeout(verifyToastTimerRef.current)
        setVerifyToast(t('verification.verificationComplete', { name }))
        verifyToastTimerRef.current = setTimeout(() => setVerifyToast(null), VERIFY_TOAST_DURATION_MS)
      }

      // Advance the sequential "Verify All" queue if this PDF was the active one.
      if (verifyAllActiveRef.current && verifyAllCurrentRef.current === pdfId) {
        verifyAllCurrentRef.current = null
        void processNextInQueueRef.current?.()
      }
    }
  }, [summaryStateByPdf, allPdfs])

  // Sequential queue runner. Stored in a ref so the completion useEffect can
  // call it without becoming a dependency cycle.
  const processNextInQueueRef = useRef<(() => Promise<void>) | null>(null)
  const processNextInQueue = useCallback(async () => {
    const generation = verifyAllGenerationRef.current
    const isCurrentRun = () =>
      verifyAllActiveRef.current && verifyAllGenerationRef.current === generation

    while (isCurrentRun()) {
      const next = verifyAllQueueRef.current.shift()
      if (!next) {
        verifyAllActiveRef.current = false
        verifyAllCurrentRef.current = null
        setVerifyAllActive(false)
        return
      }
      const startGen = beginPdfStarting(next)
      try {
        await loadSourcesFn(next)
        if (!isCurrentRun()) return
        const src = useSourcesStore.getState().sourcesByPdf[next] ?? []
        if (src.length === 0) continue

        // Populate sourceOrder + sanitized verifyTexts before classifying so
        // mlPredictions keys match startVerification / startVerificationNonValidForPdf
        // and avoid a duplicate /api/exclusion/classify round-trip per unvisited PDF.
        useVerificationStore.getState().initSourceVerifyState(next, src)

        // Ensure ML exclusion predictions are populated (or awaited if already
        // in-flight) before snapshotting Muaf state for this PDF.
        const preVerifyTexts = useVerificationStore.getState().verifyTexts
        const textsToClassify = src
          .map(s => preVerifyTexts[s.id] ?? s.text ?? '')
          .filter(Boolean)
        if (textsToClassify.length > 0) {
          await useSettingsStore.getState().classifyExclusionTexts(textsToClassify)
          if (!isCurrentRun()) return
        }

        // Snapshot Muaf state for this PDF's sources. We need it for both
        // modes — without it, a PDF whose sources are all Muaf would stage
        // pendingVerifyPdfIdsRef + verifyAllCurrentRef and then return
        // without producing any WS events. The completion effect waits on
        // summary.completed, which never arrives, so the queue would hang
        // and the global button would stay stuck on Stop.
        const ss = useSettingsStore.getState()
        const exclusionEntries = ss.exclusionEntries
        const exclCfg = buildExclusionConfig(ss.settings, ss.mlExclusionReady)
        const mlPreds = ss.mlPredictions
        const muafReasons = getMuafReasons(t)
        const verifyTextsSnapshot = useVerificationStore.getState().verifyTexts
        const enabledSourcesSnapshot = useVerificationStore.getState().enabledSources
        const isMuaf = (sourceId: string, fallbackText: string) => {
          const text = verifyTextsSnapshot[sourceId] ?? fallbackText
          return computeExclusion(
            text,
            enabledSourcesSnapshot[sourceId],
            exclusionEntries,
            muafReasons,
            exclCfg,
            mlPreds[normalizeExclusionCacheKey(text)],
          ).excluded
        }

        if (verifyAllModeRef.current === 'nonValid') {
          const store = useVerificationStore.getState()
          // Ensure cached results are in memory before filtering — a PDF the user
          // hasn't opened this session may have empty resultsByPdf, racing the
          // passive auto-load effect.
          await store.loadResults(next)
          if (!isCurrentRun()) return
          const { resultsByPdf } = useVerificationStore.getState()
          const pdfResults = resultsByPdf[next] ?? {}
          const hasNonValid = src.some(s => {
            if (isMuaf(s.id, s.text)) return false
            return shouldVerifyNonValid(pdfResults[s.id])
          })
          if (!hasNonValid) continue

          if (!isCurrentRun()) return
          store.initSourceVerifyState(next, src)
          verifyAllCurrentRef.current = next
          selectPdf(next)
          pendingVerifyPdfIdsRef.current.add(next)
          forceGsPdfIdsRef.current.add(next)
          const started = await useVerificationStore.getState().startVerificationNonValidForPdf(next)
          if (!started) {
            pendingVerifyPdfIdsRef.current.delete(next)
            forceGsPdfIdsRef.current.delete(next)
            if (verifyAllCurrentRef.current === next) verifyAllCurrentRef.current = null
            if (isCurrentRun()) continue
          }
          return
        }

        const hasVerifiable = src.some(s => !isMuaf(s.id, s.text))
        if (!hasVerifiable) continue

        if (!isCurrentRun()) return

        verifyAllCurrentRef.current = next
        selectPdf(next)
        pendingVerifyPdfIdsRef.current.add(next)
        autoGsPdfIdsRef.current.add(next)
        const started = await useVerificationStore.getState().startVerification([next])
        if (!started) {
          pendingVerifyPdfIdsRef.current.delete(next)
          autoGsPdfIdsRef.current.delete(next)
          if (verifyAllCurrentRef.current === next) verifyAllCurrentRef.current = null
          if (isCurrentRun()) continue
        }
        return
      } finally {
        endPdfStarting(next, startGen)
      }
    }
  }, [selectPdf, t, beginPdfStarting, endPdfStarting])
  processNextInQueueRef.current = processNextInQueue

  const orderedSources = useMemo(() => {
    const sourceMap = new Map(sources.map(s => [s.id, s]))
    return orderedSourceIds.map(id => sourceMap.get(id)).filter(Boolean) as typeof sources
  }, [sources, orderedSourceIds])

  const [mlClassifyScheduled, setMlClassifyScheduled] = useState(false)

  // Classify visible PDF sources with the lightweight ONNX exclusion model
  // whenever sources change, card text is edited (debounced), or mode switches to ML.
  useEffect(() => {
    if (!exclusionConfig.enabled || exclusionConfig.mode !== 'ml' || orderedSources.length === 0) {
      setMlClassifyScheduled(false)
      return
    }
    const existing = useSettingsStore.getState().mlPredictions
    const texts: string[] = []
    for (const s of orderedSources) {
      const raw = verifyTexts[s.id] ?? s.text ?? ''
      if (!raw) continue
      const key = normalizeExclusionCacheKey(raw)
      if (!key || key in existing) continue
      texts.push(raw)
    }
    if (texts.length === 0) {
      setMlClassifyScheduled(false)
      return
    }
    setMlClassifyScheduled(true)
    const timer = setTimeout(() => {
      setMlClassifyScheduled(false)
      void classifyExclusionTexts(texts)
    }, 200)
    return () => {
      clearTimeout(timer)
      setMlClassifyScheduled(false)
    }
  }, [orderedSources, verifyTexts, exclusionConfig.enabled, exclusionConfig.mode, mlExclusionReady, classifyExclusionTexts])

  const hasInFlightMlForCurrentPdf = useMemo(() => {
    if (!exclusionConfig.enabled || exclusionConfig.mode !== 'ml' || mlInFlightKeys.size === 0) return false
    for (const source of orderedSources) {
      const text = verifyTexts[source.id] ?? source.text ?? ''
      const key = normalizeExclusionCacheKey(text)
      if (key && mlInFlightKeys.has(key)) return true
    }
    return false
  }, [exclusionConfig.enabled, exclusionConfig.mode, mlInFlightKeys, orderedSources, verifyTexts])

  const isExclusionClassifying =
    exclusionConfig.enabled &&
    exclusionConfig.mode === 'ml' &&
    orderedSources.length > 0 &&
    (mlExclusionLoading || mlClassifyScheduled || hasInFlightMlForCurrentPdf)

  const sourceCards = useMemo(
    () => orderedSources.map(source => {
      const override = enabledSources[source.id]
      const text = verifyTexts[source.id] ?? source.text ?? ''
      const exclusion = computeExclusion(
        text,
        override,
        exclusionEntries,
        muafReasons,
        exclusionConfig,
        mlPredictions[normalizeExclusionCacheKey(text)],
      )
      return {
        source,
        result: results[source.id] as VerificationResult | undefined,
        // `enabled` here means "effectively enabled" — false for any Muaf
        // card, regardless of whether the cause is auto (word/URL) or a
        // user disable. The X/Y count and the sort-by-enabled key both
        // read this field.
        enabled: !exclusion.excluded,
        exclusion,
      }
    }),
    [orderedSources, results, enabledSources, verifyTexts, exclusionEntries, muafReasons, exclusionConfig, mlPredictions],
  )

  const enabledCount = useMemo(
    () => sourceCards.filter(c => c.enabled).length,
    [sourceCards],
  )
  // Count of sources that auto-rules alone would keep enabled — what you
  // get when every per-source override is cleared. Drives the third state
  // of the bulk-toggle button: "Enable only non-Excluded".
  const nonMuafCount = useMemo(() => {
    return orderedSources.filter(source => {
      const text = verifyTexts[source.id] ?? source.text ?? ''
      return !computeExclusion(
        text,
        undefined,
        exclusionEntries,
        muafReasons,
        exclusionConfig,
        mlPredictions[normalizeExclusionCacheKey(text)],
      ).excluded
    }).length
  }, [orderedSources, verifyTexts, exclusionEntries, muafReasons, exclusionConfig, mlPredictions])

  // --- Left panel sorting (persisted in store) ---
  const { togglePdfSort } = useVerificationStore.getState()

  // Per-PDF display counts for the match (high/medium/low) and decision
  // (valid/citation/fabricated) pills; see pdf-overview.ts.
  const displayCountsByPdf = pdfOverview

  const sortedPdfs = useMemo(() => {
    // Free mode: read order from pdfOrder, append any new PDFs at the end,
    // skip ids that no longer exist. Doesn't depend on summaries, so the
    // list stays put while verifications finish.
    if (pdfSortKey === 'free') {
      const byId = new Map(pdfs.map(p => [p.id, p]))
      const out: typeof pdfs = []
      const seen = new Set<string>()
      for (const id of pdfOrder) {
        const pdf = byId.get(id)
        if (pdf) { out.push(pdf); seen.add(id) }
      }
      for (const pdf of pdfs) if (!seen.has(pdf.id)) out.push(pdf)
      return out
    }
    const list = [...pdfs]
    const dir = pdfSortAsc ? 1 : -1
    // displayCountsByPdf already accounts for the snapshot fallback during
    // a re-verify, so the row no longer drops to the bottom and climbs
    // back as live counts decrement and recover — they update smoothly.
    const getSortValues = (pdfId: string) => {
      return displayCountsByPdf[pdfId] ?? { high: 0, medium: 0, low: 0, valid: 0, citation: 0, fabricated: 0 }
    }
    list.sort((a, b) => {
      const sa = summaryStateByPdf[a.id]
      const sb = summaryStateByPdf[b.id]
      if (pdfSortKey === 'name') return dir * a.name.localeCompare(b.name)
      if (pdfSortKey === 'status') {
        // Tiers ordered so the default first-click direction (desc) puts
        // the list top→bottom as: in-progress → untouched → partial → completed.
        // When there are no in-progress PDFs (the typical state when the user
        // first clicks the sort button) untouched lands at the top.
        const tier = (pdfId: string, s: typeof sa) => {
          const overview = pdfOverview[pdfId]
          const running = overview
            ? overview.running
            : s === 'running'
          if (running) return 3
          if (!s) return 2
          if (s !== 'completed') return 1
          return 0
        }
        return dir * (tier(a.id, sa) - tier(b.id, sb))
      }
      const va = getSortValues(a.id)
      const vb = getSortValues(b.id)
      if (pdfSortKey === 'high') return dir * (va.high - vb.high)
      if (pdfSortKey === 'medium') return dir * (va.medium - vb.medium)
      if (pdfSortKey === 'low') return dir * (va.low - vb.low)
      if (pdfSortKey === 'valid') return dir * (va.valid - vb.valid)
      if (pdfSortKey === 'citation') return dir * (va.citation - vb.citation)
      if (pdfSortKey === 'fabricated') return dir * (va.fabricated - vb.fabricated)
      return 0
    })
    return list
  }, [pdfs, pdfSortKey, pdfSortAsc, pdfOrder, summaryStateByPdf, displayCountsByPdf, pdfOverview])

  // --- Center panel sorting (persisted in store) ---
  const { toggleCardSort } = useVerificationStore.getState()

  // Default first-click direction (desc) on `decision` puts Valid first;
  // see sortSourceCards for the inversion that makes that happen.
  const sortedSourceCards = useMemo(
    () => sortSourceCards(sourceCards, cardSortKey as CardSortMode, cardSortAsc),
    [sourceCards, cardSortKey, cardSortAsc],
  )

  // Always reload sources when a PDF is selected or when the user navigates
  // back to the verification page (sources may have changed on parsing page).
  // Load results before initSourceVerifyState so stale result IDs from the
  // cache are pruned against the latest source list.
  useEffect(() => {
    if (!effectivePdfId) return
    let cancelled = false
    const { loadResults, initSourceVerifyState } = useVerificationStore.getState()
    ;(async () => {
      await Promise.all([
        loadSourcesFn(effectivePdfId),
        loadResults(effectivePdfId),
      ])
      if (cancelled || !usePdfStore.getState().pdfs.some(p => p.id === effectivePdfId)) return
      const s = useSourcesStore.getState().sourcesByPdf[effectivePdfId] ?? []
      initSourceVerifyState(effectivePdfId, s)
    })()
    return () => { cancelled = true }
  }, [effectivePdfId])

  // Drop any stale source selection when the active PDF changes — otherwise
  // the right-side detail panel keeps reading a foreign selectedSourceId and
  // shows "[?]", a dead Verify button, disabled Mark-as buttons, and
  // Scholar/Google buttons that search the previous card's title. Skip when
  // a cross-PDF right-click jump is targeting the new pdf so the jump effect
  // below can apply its selection without a one-frame flicker.
  useEffect(() => {
    pendingScrollCardIdRef.current = null
    if (pendingJumpRef.current && pendingJumpRef.current.pdfId === effectivePdfId) return
    pendingJumpRef.current = null
    useVerificationStore.getState().selectSource(null)
  }, [effectivePdfId])

  // Auto-load cached sources and results for all approved PDFs — including
  // any newly imported after initial mount, so left-panel count pills appear
  // accurately (filtering out Muaf and stale entries) without the user having
  // to click each PDF first.
  const autoLoadedPdfIdsRef = useRef<Set<string>>(new Set())
  useEffect(() => {
    const currentIds = new Set(pdfs.map(p => p.id))
    for (const id of Array.from(autoLoadedPdfIdsRef.current)) {
      if (!currentIds.has(id)) autoLoadedPdfIdsRef.current.delete(id)
    }
    if (pdfs.length === 0) return
    const pending = pdfs.filter(p => !autoLoadedPdfIdsRef.current.has(p.id))
    if (pending.length === 0) return
    for (const p of pending) autoLoadedPdfIdsRef.current.add(p.id)
    const { loadResults } = useVerificationStore.getState()
    ;(async () => {
      for (const pdf of pending) {
        if (!usePdfStore.getState().pdfs.some(p => p.id === pdf.id)) continue
        if (!useSourcesStore.getState().sourcesByPdf[pdf.id]) {
          await loadSourcesFn(pdf.id)
        }
        if (!usePdfStore.getState().pdfs.some(p => p.id === pdf.id)) continue
        await loadResults(pdf.id)
      }
    })()
  }, [pdfs])

  const [cardSearchQuery, setCardSearchQuery] = useState('')

  // Search bar stays centred under the header tabs with equal gaps to both
  // button groups. Equal gaps around a centred bar need the groups' inner
  // edges mirrored around the tab centre, so the narrower group is given a
  // min-width (its buttons flex-grow to fill it). Callback ref because the
  // toolbar mounts/unmounts with the selected PDF.
  const cardToolbarCleanupRef = useRef<(() => void) | null>(null)
  const cardToolbarRef = useCallback((el: HTMLDivElement | null) => {
    cardToolbarCleanupRef.current?.()
    cardToolbarCleanupRef.current = null
    if (!el) return
    const leftEl = el.firstElementChild as HTMLElement | null
    const rightEl = el.lastElementChild as HTMLElement | null
    if (!leftEl || !rightEl) return
    const SEARCH_GAP = 12
    const update = () => {
      const rootStyle = getComputedStyle(document.documentElement)
      const tabL = parseFloat(rootStyle.getPropertyValue('--tab-left-vp'))
      const tabR = parseFloat(rootStyle.getPropertyValue('--tab-right-vp'))
      const hasTabs = Number.isFinite(tabL) && Number.isFinite(tabR)
      // Measure the groups at their natural width.
      leftEl.style.minWidth = ''
      rightEl.style.minWidth = ''
      const tb = el.getBoundingClientRect()
      if (tb.width === 0) return // page hidden (other tab)
      const lr = leftEl.getBoundingClientRect()
      const rr = rightEl.getBoundingClientRect()
      if (hasTabs) {
        const center = (tabL + tabR) / 2 - tb.left
        const leftOuter = lr.left - tb.left
        const rightOuter = rr.right - tb.left
        // Distance from the centre to each group's inner edge; the tighter
        // side wins and the other group is stretched to the same distance.
        const s = Math.max(0, Math.min(center - (lr.right - tb.left), (rr.left - tb.left) - center))
        leftEl.style.minWidth = `${Math.max(0, center - s - leftOuter)}px`
        rightEl.style.minWidth = `${Math.max(0, rightOuter - (center + s))}px`
      }
      // Measure actual post-layout inner edges so the left and right gaps
      // around the search bar are always strictly equal.
      const lrAfter = leftEl.getBoundingClientRect()
      const rrAfter = rightEl.getBoundingClientRect()
      const leftEdge = lrAfter.right - tb.left
      const rightEdge = rrAfter.left - tb.left
      const avail = Math.max(0, rightEdge - leftEdge)
      const maxSearchWidth = hasTabs ? (tabR - tabL) : avail
      const searchWidth = Math.max(0, Math.min(avail - SEARCH_GAP * 2, maxSearchWidth))
      const searchLeft = leftEdge + (avail - searchWidth) / 2
      el.style.setProperty('--search-left', `${searchLeft}px`)
      el.style.setProperty('--search-width', `${searchWidth}px`)
    }
    update()
    let rafId = 0
    const scheduleUpdate = () => {
      cancelAnimationFrame(rafId)
      rafId = requestAnimationFrame(update)
    }
    const ro = new ResizeObserver(scheduleUpdate)
    ro.observe(el)
    ro.observe(leftEl)
    ro.observe(rightEl)
    const tabNav = document.querySelector('nav')
    if (tabNav) ro.observe(tabNav)
    window.addEventListener('resize', scheduleUpdate)
    cardToolbarCleanupRef.current = () => {
      cancelAnimationFrame(rafId)
      ro.disconnect()
      window.removeEventListener('resize', scheduleUpdate)
    }
  }, [])
  // Toolbar funnel toggle: show only Fabricated/Citation cards. Sticky across
  // verified PDFs, but automatically bypassed on unverified PDFs (where no
  // card has a decision yet) so switching to an unverified PDF never shows an
  // empty canvas.
  const [hideValid, setHideValid] = useState(false)
  const hasFilterableResults = effectivePdfId
    ? hasSettledDecisions(pdfOverview[effectivePdfId])
    : false
  const effectiveHideValid = hideValid && hasFilterableResults

  // If the user stays on an unverified PDF and starts verifying it, disarm a
  // sticky hideValid carried over from an earlier PDF when the first settled
  // result arrives — otherwise cards would vanish mid-run even though the
  // filter button looked disabled a moment ago.
  const prevFilterContextRef = useRef<{ pdfId: string | null; hasFilterable: boolean }>({
    pdfId: null,
    hasFilterable: false,
  })
  useEffect(() => {
    const prev = prevFilterContextRef.current
    prevFilterContextRef.current = { pdfId: effectivePdfId, hasFilterable: hasFilterableResults }
    if (
      hideValid
      && effectivePdfId !== null
      && prev.pdfId === effectivePdfId
      && !prev.hasFilterable
      && hasFilterableResults
    ) {
      setHideValid(false)
    }
  }, [effectivePdfId, hasFilterableResults, hideValid])

  // Best-match card "More" toggle and DB carousel selection. Both reset
  // whenever the user selects a different source so each card opens on its
  // best result in compact layout.
  const [matchExpanded, setMatchExpanded] = useState(false)
  const [selectedMatchDb, setSelectedMatchDb] = useState<string | null>(null)
  useEffect(() => { setSelectedMatchDb(null); setMatchExpanded(false) }, [selectedSourceId])

  const filteredSourceCards = useMemo(() => {
    // Muaf and never-verified cards carry no meaningful decision, so the
    // "hide valid" view drops them along with Valid ones.
    const base = effectiveHideValid
      ? sortedSourceCards.filter(c =>
          !c.exclusion.excluded && c.result !== undefined &&
          effectiveDecisionTag(c.result) !== 'valid')
      : sortedSourceCards
    const q = cardSearchQuery.trim().toLowerCase()
    if (!q) return base
    const matched = base.filter(card => {
      const text = (verifyTexts[card.source.id] ?? card.source.text ?? '').toLowerCase()
      const ref = String(card.source.ref_number ?? '')
      return text.includes(q) || ref.includes(q)
    })
    const rank = (card: typeof matched[number]) => {
      const ref = String(card.source.ref_number ?? '')
      if (ref === q) return 0
      if (ref.startsWith(q)) return 1
      if (ref.includes(q)) return 2
      return 3
    }
    return [...matched].sort((a, b) => rank(a) - rank(b))
  }, [sortedSourceCards, cardSearchQuery, verifyTexts, effectiveHideValid])

  // Drag and drop state
  const [dragSourceId, setDragSourceId] = useState<string | null>(null)
  const [dropTargetIdx, setDropTargetIdx] = useState<number | null>(null)

  // PDF row drag-drop state (left panel). Kept separate from source-card
  // drag state so the two systems don't interfere.
  const [pdfDragId, setPdfDragId] = useState<string | null>(null)
  const [pdfDropTargetIdx, setPdfDropTargetIdx] = useState<number | null>(null)

  function onDragStart(e: React.DragEvent, sourceId: string) {
    setDragSourceId(sourceId)
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('text/plain', sourceId)
  }

  function onDragOver(e: React.DragEvent, idx: number) {
    e.preventDefault()
    e.dataTransfer.dropEffect = 'move'
    setDropTargetIdx(idx)
  }

  function onDrop(e: React.DragEvent, toId: string) {
    e.preventDefault()
    if (!effectivePdfId || !dragSourceId) {
      setDragSourceId(null)
      setDropTargetIdx(null)
      return
    }
    // Snapshot the order the user is currently SEEING (post-sort) so the
    // manual-mode result preserves their visual context. Using the natural
    // order here would jarringly reshuffle every other card on drop.
    const visibleOrder = sortedSourceCards.map(c => c.source.id)
    const fromIdx = visibleOrder.indexOf(dragSourceId)
    const toIdx = visibleOrder.indexOf(toId)
    if (fromIdx >= 0 && toIdx >= 0 && fromIdx !== toIdx) {
      const nextOrder = [...visibleOrder]
      const [moved] = nextOrder.splice(fromIdx, 1)
      nextOrder.splice(toIdx, 0, moved)
      useVerificationStore.setState(state => ({
        sourceOrder: { ...state.sourceOrder, [effectivePdfId]: nextOrder },
        cardSortKey: 'manual',
        cardSortAsc: true,
      }))
    }
    setDragSourceId(null)
    setDropTargetIdx(null)
  }

  function onDragEnd() {
    setDragSourceId(null)
    setDropTargetIdx(null)
  }

  function onPdfDragStart(e: React.DragEvent, pdfId: string) {
    setPdfDragId(pdfId)
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('text/plain', pdfId)
  }

  function onPdfDragOver(e: React.DragEvent, idx: number) {
    if (!pdfDragId) return
    e.preventDefault()
    e.dataTransfer.dropEffect = 'move'
    setPdfDropTargetIdx(idx)
  }

  function onPdfDrop(e: React.DragEvent, toIdx: number) {
    e.preventDefault()
    if (!pdfDragId) return
    const baseOrder = sortedPdfs.map(p => p.id)
    const fromIdx = baseOrder.indexOf(pdfDragId)
    setPdfDragId(null)
    setPdfDropTargetIdx(null)
    if (fromIdx < 0 || fromIdx === toIdx) return

    const cutoff = Math.min(verifyCutoffIndex, baseOrder.length)
    const fromAbove = fromIdx < cutoff
    const droppedAbove = toIdx < cutoff

    useVerificationStore.getState().reorderPdfs(fromIdx, toIdx, baseOrder)

    // Crossed the bar: nudge cutoff so the non-dragged PDFs keep their group.
    if (fromAbove !== droppedAbove) {
      const next = droppedAbove ? cutoff + 1 : cutoff - 1
      setVerifyCutoffIndex(Math.max(0, Math.min(baseOrder.length, next)))
    }
  }

  function onPdfDragEnd() {
    setPdfDragId(null)
    setPdfDropTargetIdx(null)
  }

  // Verify-All cutoff divider: refs to each PDF item so we can compute which
  // slot the cursor is over during a drag.
  const pdfItemRefs = useRef<Map<string, HTMLDivElement>>(new Map())
  const setPdfItemRef = useCallback((id: string) => (el: HTMLDivElement | null) => {
    if (el) pdfItemRefs.current.set(id, el)
    else pdfItemRefs.current.delete(id)
  }, [])
  const [cutoffDragging, setCutoffDragging] = useState(false)

  function startCutoffDrag(e: React.MouseEvent<HTMLDivElement>) {
    e.preventDefault()
    setCutoffDragging(true)
  }

  // Auto-resize textarea
  const autoResize = useCallback((el: HTMLTextAreaElement) => {
    el.style.height = 'auto'
    el.style.height = el.scrollHeight + 'px'
  }, [])

  // Compute running state for toggle buttons
  const isAnyVerifying = useMemo(
    () => Object.values(pdfOverview).some(o => o.running),
    [pdfOverview],
  )

  const isPdfVerifying = useCallback(
    (pdfId: string) => pdfOverview[pdfId]?.running ?? false,
    [pdfOverview],
  )

  const isPdfStarting = useCallback(
    (pdfId: string) => startingVerifyPdfIds.has(pdfId) && !isPdfVerifying(pdfId),
    [startingVerifyPdfIds, isPdfVerifying],
  )

  const isAnyStarting = useMemo(
    () => Array.from(startingVerifyPdfIds).some(id => !isPdfVerifying(id)),
    [startingVerifyPdfIds, isPdfVerifying],
  )

  // Actions
  async function handleStartOrCancel(mode: 'all' | 'nonValid' = 'all') {
    if (verifyAllActiveRef.current || isAnyVerifying || isAnyStarting) {
      // Stop the queue and cancel the in-flight PDF (if any).
      verifyAllGenerationRef.current++
      verifyAllActiveRef.current = false
      verifyAllQueueRef.current = []
      setVerifyAllActive(false)
      clearAllPdfStarting()
      const cur = verifyAllCurrentRef.current
      verifyAllCurrentRef.current = null
      if (cur) {
        cancelScheduledScholarStart(cur)
        autoGsPdfIdsRef.current.delete(cur)
        forceGsPdfIdsRef.current.delete(cur)
        deferredToastNamesRef.current.delete(cur)
        pendingVerifyPdfIdsRef.current.delete(cur)
        await useVerificationStore.getState().cancelPdf(cur)
      } else {
        // Clear all tracking refs so the completion effect doesn't
        // trigger Scholar scans for cancelled verifications.
        cancelScheduledScholarStart()
        autoGsPdfIdsRef.current.clear()
        forceGsPdfIdsRef.current.clear()
        pendingVerifyPdfIdsRef.current.clear()
        deferredToastNamesRef.current.clear()
        if (isAnyVerifying) {
          await useVerificationStore.getState().cancelAll()
        }
      }
    } else {
      const cutoff = Math.min(verifyCutoffIndex, sortedPdfs.length)
      const ids = sortedPdfs.slice(0, cutoff).map(p => p.id)
      if (ids.length > 0) {
        useVerificationStore.getState().freezePdfOrder(sortedPdfs.map(p => p.id))
        verifyAllGenerationRef.current++
        verifyAllModeRef.current = mode
        verifyAllQueueRef.current = [...ids]
        verifyAllActiveRef.current = true
        setVerifyAllActive(true)
        await processNextInQueue()
      }
    }
  }

  // Tells whether `pdfId` has at least one verifiable (non-Excluded) source —
  // optionally also requiring its effective decision to be non-Valid for the
  // "verify non-Valid" path. Used by the per-PDF and global handlers to
  // skip work that would otherwise leave a stale pendingVerifyPdfIdsRef
  // entry (the completion effect waits on `summary.completed === true`,
  // which never arrives if no source ever flips to in_progress).
  const hasVerifiableSource = useCallback(
    async (pdfId: string, mode: 'all' | 'nonValid') => {
      const sources = useSourcesStore.getState().sourcesByPdf[pdfId] ?? []
      if (sources.length === 0) return false
      const initialVerifyTexts = useVerificationStore.getState().verifyTexts
      const textsToClassify = sources
        .map(s => initialVerifyTexts[s.id] ?? s.text ?? '')
        .filter(Boolean)
      if (textsToClassify.length > 0) {
        await useSettingsStore.getState().classifyExclusionTexts(textsToClassify)
      }
      const exclusionEntries = useSettingsStore.getState().exclusionEntries
      const reasons = getMuafReasons(t)
      const verifyTextsSnap = useVerificationStore.getState().verifyTexts
      const enabledSnap = useVerificationStore.getState().enabledSources
      const resultsSnap = useVerificationStore.getState().resultsByPdf[pdfId] ?? {}
      const ss = useSettingsStore.getState()
      const exclCfg = buildExclusionConfig(ss.settings, ss.mlExclusionReady)
      const mlPreds = ss.mlPredictions
      return sources.some(s => {
        const text = verifyTextsSnap[s.id] ?? s.text ?? ''
        if (
          computeExclusion(
            text,
            enabledSnap[s.id],
            exclusionEntries,
            reasons,
            exclCfg,
            mlPreds[normalizeExclusionCacheKey(text)],
          ).excluded
        ) {
          return false
        }
        if (mode === 'nonValid' && !shouldVerifyNonValid(resultsSnap[s.id])) return false
        return true
      })
    },
    [t],
  )

  async function handleVerifyOrCancelPdf(pdfId: string) {
    if (isPdfVerifying(pdfId)) {
      // If the user stops the PDF that Verify All is currently working on,
      // tear down the whole queue so the main button flips back to Verify All
      // and the completion effect doesn't advance to the next PDF.
      if (verifyAllActiveRef.current && verifyAllCurrentRef.current === pdfId) {
        verifyAllGenerationRef.current++
        verifyAllActiveRef.current = false
        verifyAllQueueRef.current = []
        verifyAllCurrentRef.current = null
        setVerifyAllActive(false)
      }
      cancelScheduledScholarStart(pdfId)
      autoGsPdfIdsRef.current.delete(pdfId)
      forceGsPdfIdsRef.current.delete(pdfId)
      deferredToastNamesRef.current.delete(pdfId)
      pendingVerifyPdfIdsRef.current.delete(pdfId)
      await useVerificationStore.getState().cancelPdf(pdfId)
    } else {
      if (startingVerifyPdfIdsRef.current.has(pdfId)) return
      const startGen = beginPdfStarting(pdfId)
      try {
        await loadSourcesFn(pdfId)
        if (!isPdfStartCurrent(pdfId, startGen)) return
        const src = useSourcesStore.getState().sourcesByPdf[pdfId] ?? []
        useVerificationStore.getState().initSourceVerifyState(pdfId, src)
        if (!await hasVerifiableSource(pdfId, 'all')) return
        if (!isPdfStartCurrent(pdfId, startGen)) return
        useVerificationStore.getState().freezePdfOrder(sortedPdfs.map(p => p.id))
        autoGsPdfIdsRef.current.add(pdfId)
        pendingVerifyPdfIdsRef.current.add(pdfId)
        const started = await useVerificationStore.getState().startVerification([pdfId])
        if (!started) {
          autoGsPdfIdsRef.current.delete(pdfId)
          pendingVerifyPdfIdsRef.current.delete(pdfId)
        }
      } finally {
        endPdfStarting(pdfId, startGen)
      }
    }
  }

  async function handleVerifyOrCancelNonValidPdf(pdfId: string) {
    if (isPdfVerifying(pdfId)) {
      if (verifyAllActiveRef.current && verifyAllCurrentRef.current === pdfId) {
        verifyAllGenerationRef.current++
        verifyAllActiveRef.current = false
        verifyAllQueueRef.current = []
        verifyAllCurrentRef.current = null
        setVerifyAllActive(false)
      }
      cancelScheduledScholarStart(pdfId)
      autoGsPdfIdsRef.current.delete(pdfId)
      forceGsPdfIdsRef.current.delete(pdfId)
      deferredToastNamesRef.current.delete(pdfId)
      pendingVerifyPdfIdsRef.current.delete(pdfId)
      await useVerificationStore.getState().cancelPdf(pdfId)
      return
    }
    if (startingVerifyPdfIdsRef.current.has(pdfId)) return
    const startGen = beginPdfStarting(pdfId)
    try {
      useVerificationStore.getState().freezePdfOrder(sortedPdfs.map(p => p.id))
      await loadSourcesFn(pdfId)
      if (!isPdfStartCurrent(pdfId, startGen)) return
      await useVerificationStore.getState().loadResults(pdfId)
      if (!isPdfStartCurrent(pdfId, startGen)) return
      const src = useSourcesStore.getState().sourcesByPdf[pdfId] ?? []
      useVerificationStore.getState().initSourceVerifyState(pdfId, src)
      if (!await hasVerifiableSource(pdfId, 'nonValid')) return
      if (!isPdfStartCurrent(pdfId, startGen)) return
      pendingVerifyPdfIdsRef.current.add(pdfId)
      forceGsPdfIdsRef.current.add(pdfId)
      const started = await useVerificationStore.getState().startVerificationNonValidForPdf(pdfId)
      if (!started) {
        pendingVerifyPdfIdsRef.current.delete(pdfId)
        forceGsPdfIdsRef.current.delete(pdfId)
      }
    } finally {
      endPdfStarting(pdfId, startGen)
    }
  }

  async function handleReverifyOrCancelSource() {
    if (!effectivePdfId || !selectedSourceId) return
    if (currentResult?.status === 'in_progress') {
      cancelScheduledScholarStart(selectedSourceId)
      pendingSingleSourceGsRef.current.delete(selectedSourceId)
      await useVerificationStore.getState().cancelSource(selectedSourceId)
    } else {
      const sourceId = selectedSourceId
      const pdfId = effectivePdfId
      if (startingReverifySourceIdsRef.current.has(sourceId)) return
      // Muaf cards never verify, so they must not stage a Scholar scan
      // either. Without this guard the pendingSingleSourceGsRef entry
      // stays around — `reverifySource` returns early without producing
      // a result update, so the effect below never sees a settled status
      // for this source. The next batch verify (any other resultsByPdf
      // change) then fires the deferred Scholar scan against the Muaf
      // source — wrong card, wrong moment.
      const card = sourceCards.find(c => c.source.id === sourceId)
      if (card?.exclusion.excluded) return
      markSourceStarting(sourceId)
      try {
        useVerificationStore.getState().freezePdfOrder(sortedPdfs.map(p => p.id))
        const text = useVerificationStore.getState().verifyTexts[sourceId]
        pendingSingleSourceGsRef.current.set(sourceId, { pdfId, seenInProgress: false })
        const started = await useVerificationStore.getState().reverifySource(pdfId, sourceId, text)
        if (!started) {
          pendingSingleSourceGsRef.current.delete(sourceId)
        } else {
          const entry = pendingSingleSourceGsRef.current.get(sourceId)
          if (entry) {
            entry.seenInProgress = true
            const r = useVerificationStore.getState().resultsByPdf[entry.pdfId]?.[sourceId]
            if (r && r.status !== 'in_progress') {
              pendingSingleSourceGsRef.current.delete(sourceId)
              const autoGs = useSettingsStore.getState().settings.auto_scholar_after_verify ?? true
              if (autoGs) {
                scheduleScholarStart(sourceId, () => useScholarScanStore.getState().startScanForSource(entry.pdfId, sourceId))
              }
            }
          }
        }
      } finally {
        unmarkSourceStarting(sourceId)
      }
    }
  }

  // When a single-source reverify finishes, trigger a per-source Scholar scan
  // for every settled status when the automatic Scholar setting is enabled.
  // Re-runs when a pending source's status changes (not on every event).
  const pendingGsKey = useVerificationStore(s => {
    let key = ''
    for (const [sourceId, entry] of pendingSingleSourceGsRef.current) {
      key += `${sourceId}:${s.resultsByPdf[entry.pdfId]?.[sourceId]?.status ?? ''};`
    }
    return key
  })
  useEffect(() => {
    const { resultsByPdf } = useVerificationStore.getState()
    for (const [sourceId, entry] of Array.from(pendingSingleSourceGsRef.current)) {
      const r = resultsByPdf[entry.pdfId]?.[sourceId]
      if (!r) continue
      if (r.status === 'in_progress') {
        entry.seenInProgress = true
        continue
      }
      if (!entry.seenInProgress) continue
      pendingSingleSourceGsRef.current.delete(sourceId)
      const autoGs = useSettingsStore.getState().settings.auto_scholar_after_verify ?? true
      if (autoGs) {
        scheduleScholarStart(sourceId, () => useScholarScanStore.getState().startScanForSource(entry.pdfId, sourceId))
      }
    }
  }, [pendingGsKey, scheduleScholarStart])

  async function handleOverride(status: 'high' | 'medium' | 'low') {
    if (!effectivePdfId || !selectedSourceId || !currentResult) return
    pendingScrollCardIdRef.current = selectedSourceId
    await useVerificationStore.getState().overrideStatus(effectivePdfId, selectedSourceId, status)
  }

  // Build a verification-report PDF (bytes) for one PDF id. Returns null when
  // there are no results to render. Used by both the single-PDF export and
  // the batch (above-cutoff) export that share the same per-PDF formatting.
  async function buildVerificationReportForPdf(
    pdfId: string,
  ): Promise<{ pdfName: string; bytes: Uint8Array } | null> {
    const pdfResults = useVerificationStore.getState().resultsByPdf[pdfId] ?? {}
    if (Object.keys(pdfResults).length === 0) return null

    const pdfName = pdfs.find(p => p.id === pdfId)?.name ?? pdfId
    let sourcesForPdf = useSourcesStore.getState().sourcesByPdf[pdfId]
    if (!sourcesForPdf) {
      await loadSourcesFn(pdfId)
      sourcesForPdf = useSourcesStore.getState().sourcesByPdf[pdfId] ?? []
    }
    const initialVerifyTexts = useVerificationStore.getState().verifyTexts
    const textsToClassify = sourcesForPdf
      .map(source => initialVerifyTexts[source.id] ?? sanitizeSourceText(source.text ?? ''))
      .filter(Boolean)
    if (textsToClassify.length > 0) {
      await useSettingsStore.getState().classifyExclusionTexts(textsToClassify)
    }

    const enabledMap = useVerificationStore.getState().enabledSources
    const progressMap = useVerificationStore.getState().sourceProgress
    const allVerifyTexts = useVerificationStore.getState().verifyTexts
    const ssReport = useSettingsStore.getState()
    const exclusionList = ssReport.exclusionEntries
    const reportMuafReasons = getMuafReasons()
    const reportExclCfg = buildExclusionConfig(ssReport.settings, ssReport.mlExclusionReady)
    const reportMlPreds = ssReport.mlPredictions

    const cards = sourcesForPdf.map(source => {
      const override = enabledMap[source.id]
      const text = allVerifyTexts[source.id] ?? sanitizeSourceText(source.text ?? '')
      const exclusion = computeExclusion(
        text,
        override,
        exclusionList,
        reportMuafReasons,
        reportExclCfg,
        reportMlPreds[normalizeExclusionCacheKey(text)],
      )
      return {
        source,
        result: pdfResults[source.id] as VerificationResult | undefined,
        progress: progressMap[source.id],
        enabled: !exclusion.excluded,
        exclusion,
      }
    })
    // Respect the middle-pane sort order (sorted but unfiltered), and exclude
    // Muaf sources (manual disable, word-list match, or non-DOI URL) so the
    // report reflects what the user actually verified/kept. Also drop sources
    // with no result entry — those are "never searched" (gray status bar) and
    // carry no info.
    const sortedSourcesForExport = sortSourceCards(cards, cardSortKey as CardSortMode, cardSortAsc)
      .filter(c => !c.exclusion.excluded)
      .filter(c => pdfResults[c.source.id] !== undefined)
      .map(c => c.source)

    const reportSources = sortedSourcesForExport.map(s => {
      const r = pdfResults[s.id]
      const bm = r?.best_match
      const refText = allVerifyTexts[s.id] ?? sanitizeSourceText(s.text ?? '')
      // Prefer backend-provided URLs (built from NER-extracted title).
      // Fall back to local computation only when backend URLs aren't available.
      let scholarUrl = r?.scholar_url
      let googleUrl = r?.google_url
      if (!scholarUrl || !googleUrl) {
        const cacheKey = `${s.id}::${refText}`
        const extractedTitle = parsedTitles[cacheKey]?.trim() ?? ''
        const searchText = extractedTitle
          ? sanitizeSourceTextForSearch(extractedTitle)
          : sanitizeSourceTextForSearch(refText)
        if (!scholarUrl && searchText) scholarUrl = buildDbSearchUrl('Google Scholar', searchText)
        if (!googleUrl && searchText) googleUrl = googleSearchUrl(searchText)
      }
      return {
        refNumber: s.ref_number ?? 0,
        text: refText,
        status: r?.status ?? 'pending',
        problemTags: r?.problem_tags ?? [],
        decisionTag: (r?.decision_tag ?? 'valid') as 'valid' | 'citation' | 'fabricated',
        decisionTagOverride: (r?.decision_tag_override ?? null) as 'valid' | 'citation' | 'fabricated' | null,
        tagOverrides: r?.tag_overrides,
        scholarUrl,
        googleUrl,
        bestMatch: bm ? {
          title: bm.title,
          authors: bm.authors,
          year: bm.year,
          journal: bm.journal,
          doi: bm.doi,
          url: bm.url,
          database: bm.database,
          score: bm.score,
          titleSimilarity: bm.match_details?.title_similarity ?? 0,
          authorMatch: bm.match_details?.author_match ?? 0,
          yearMatch: bm.match_details?.year_match ?? 0,
          volume: bm.volume,
          issue: bm.issue,
          pages: bm.pages,
          publisher: bm.publisher,
          editor: bm.editor,
          documentType: bm.document_type,
          language: bm.language,
          issn: bm.issn,
          isbn: bm.isbn,
        } : undefined,
      }
    })

    let highCount = 0
    let mediumCount = 0
    let lowCount = 0
    let validCount = 0
    let citationCount = 0
    let fabricatedCount = 0
    for (const source of sortedSourcesForExport) {
      const r = pdfResults[source.id]
      if (r?.status === 'high') highCount++
      else if (r?.status === 'medium') mediumCount++
      else if (r?.status === 'low') lowCount++
      const decision = effectiveDecisionTag(r)
      if (decision === 'valid') validCount++
      else if (decision === 'citation') citationCount++
      else if (decision === 'fabricated') fabricatedCount++
    }

    const includeBibliographic = useSettingsStore.getState().settings.report_include_bibliographic ?? true
    const { generateVerificationReport } = await import('../../pdf/verification-report-writer')
    const pdfBytes = await generateVerificationReport({
      pdfName,
      summary: {
        high: highCount,
        medium: mediumCount,
        low: lowCount,
        total: sortedSourcesForExport.length,
        valid: validCount,
        citation: citationCount,
        fabricated: fabricatedCount,
      },
      sources: reportSources,
      includeBibliographic,
      labels: {
        header: t('verification.exportPdfHeader'),
        high: t('verification.status.high'),
        medium: t('verification.status.medium'),
        low: t('verification.status.low'),
        problems: t('verification.exportPdfProblems'),
        noMatch: t('verification.exportPdfNoMatch'),
        sourcesLabel: t('verification.exportPdfSources'),
        titleTag: t('verification.titleShort'),
        validTag: t('verification.validTag'),
        citationTag: t('verification.citationTag'),
        fabricatedTag: t('verification.fabricatedTag'),
        tagLabel: (tag: string) => problemTagLabel(tag),
        bibliographic: t('verification.bibliographic'),
        volume: t('verification.volume'),
        issue: t('verification.issue'),
        pages: t('verification.pages'),
        publisher: t('verification.publisher'),
        editor: t('verification.editor'),
        documentType: t('verification.documentType'),
        language: t('verification.language'),
        issn: t('verification.issn'),
        isbn: t('verification.isbn'),
        highestMatch: t('verification.exportPdfHighestMatch'),
        problemDesc: {
          authors: t('verification.problemDesc.authors'),
          title: t('verification.problemDesc.title'),
          year: t('verification.problemDesc.year'),
          journal: t('verification.problemDesc.journal'),
          doi: t('verification.problemDesc.doi'),
        },
        total: t('verification.exportPdfTotal'),
        matchGroup: t('verification.exportPdfMatchGroup'),
        decisionGroup: t('verification.exportPdfDecisionGroup'),
        reviewNotice: t('verification.exportPdfReviewNotice'),
      },
    })

    return { pdfName, bytes: pdfBytes }
  }

  async function handleExportVerificationReport() {
    if (!effectivePdfId) return
    const pdfResults = useVerificationStore.getState().resultsByPdf[effectivePdfId]
    if (!pdfResults || Object.keys(pdfResults).length === 0) {
      window.alert(t('verification.exportPdfNoResults'))
      return
    }
    setExportingReport(true)
    try {
      const pdfName = pdfs.find(p => p.id === effectivePdfId)?.name ?? effectivePdfId
      const defaultName = `${pdfName.replace(/\.[^.]+$/, '')}-verification.pdf`
      const configuredDir = useSettingsStore.getState().settings.exported_pdf_dir?.trim()

      let target: string | null
      if (configuredDir) {
        target = buildDefaultSavePath(configuredDir, defaultName)
      } else {
        target = await hostAPI.showSaveAs({
          title: t('verification.exportPdf'),
          defaultPath: defaultName,
          filters: [{ name: 'PDF Files', extensions: ['pdf'] }],
        })
      }
      if (!target) return

      const built = await buildVerificationReportForPdf(effectivePdfId)
      if (!built) {
        window.alert(t('verification.exportPdfNoResults'))
        return
      }

      await hostAPI.writePdfFile(target, built.bytes)
      setVerifyToast(t('verification.exportPdfDone', { name: target.split(/[\\/]/).pop() ?? target }))
      if (verifyToastTimerRef.current) clearTimeout(verifyToastTimerRef.current)
      verifyToastTimerRef.current = setTimeout(() => setVerifyToast(null), VERIFY_TOAST_DURATION_MS)
    } catch (err) {
      console.error('[VerificationPage] report PDF export failed:', err)
      window.alert(t('verification.exportFailed', { error: err instanceof Error ? err.message : String(err) }))
    } finally {
      setExportingReport(false)
    }
  }

  async function handleExportBatchVerificationReports() {
    const effectiveCutoff = Math.min(verifyCutoffIndex, sortedPdfs.length)
    const aboveBar = sortedPdfs.slice(0, effectiveCutoff)
    const candidates = aboveBar.filter(
      p => pdfOverview[p.id]?.hasResults ?? false,
    )
    if (candidates.length === 0) {
      window.alert(t('verification.exportPdfBatchNothing'))
      return
    }

    setExportingReport(true)
    let exported = 0
    let failed = 0
    try {
      const configuredDir = useSettingsStore.getState().settings.exported_pdf_dir?.trim()
      const dir = configuredDir || (await hostAPI.selectDirectory())
      if (!dir) return

      for (const pdf of candidates) {
        try {
          const built = await buildVerificationReportForPdf(pdf.id)
          if (!built) continue
          const filename = `${built.pdfName.replace(/\.[^.]+$/, '')}-verification.pdf`
          await hostAPI.writePdfFile(buildDefaultSavePath(dir, filename), built.bytes)
          exported++
        } catch (e) {
          console.error('[VerificationPage] batch export failed for', pdf.name, e)
          failed++
        }
      }
      const total = aboveBar.length
      const skipped = total - exported
      setVerifyToast(t('verification.exportPdfBatchDone', { exported, total, skipped }))
      if (verifyToastTimerRef.current) clearTimeout(verifyToastTimerRef.current)
      verifyToastTimerRef.current = setTimeout(() => setVerifyToast(null), VERIFY_TOAST_DURATION_MS)
      if (failed > 0 && exported === 0) {
        window.alert(t('verification.exportBatchFailed', { count: failed }))
      }
    } catch (err) {
      console.error('[VerificationPage] batch report PDF export failed:', err)
      window.alert(t('verification.exportFailed', { error: err instanceof Error ? err.message : String(err) }))
    } finally {
      setExportingReport(false)
    }
  }

  async function openExternal(url: string) {
    try { await hostAPI.openExternal(url) }
    catch { window.open(url, '_blank') }
  }

  const { selectSource, setVerifyText, resetVerifyText, toggleSourceEnabled, setAllEnabled, clearEnabledOverrides } = useVerificationStore.getState()

  // Get progress for selected source (used in right panel for DB links)
  const selectedProgress = useVerificationStore(s => (selectedSourceId ? s.sourceProgress[selectedSourceId] : undefined))

  const [browserOverlayOpen, setBrowserOverlayOpen] = useState(false)
  const [browserOverlayUrl, setBrowserOverlayUrl] = useState('https://www.google.com/')
  const [browserOverlayHeight, setBrowserOverlayHeight] = useState(360)
  const browserOverlayRef = useRef<HTMLDivElement | null>(null)
  const [overlayResizing, setOverlayResizing] = useState(false)
  const overlayResizeStartRef = useRef<{ y: number; height: number } | null>(null)
  // Last observed panel height — used to translate panel resizes into overlay
  // resizes that preserve the gap above the overlay (so the overlay's top edge
  // stays put as the window grows/shrinks).
  const prevPanelHeightRef = useRef<number | null>(null)
  const pendingCaptchaExpandRef = useRef(false)
  const browserWebviewRef = useRef<any>(null)
  const [browserCanGoBack, setBrowserCanGoBack] = useState(false)
  const [browserCanGoForward, setBrowserCanGoForward] = useState(false)
  const [browserCurrentUrl, setBrowserCurrentUrl] = useState('')
  const [browserZoomFactor, setBrowserZoomFactor] = useState(1)
  const browserZoomFactorRef = useRef(1)

  // While the overlay is open, hoist the selected card to the top of the
  // displayed list — but only when it's actually needed. If scroll-to-top can
  // already place the clicked card flush with the panel top, leave the order
  // alone. Otherwise (the bottom region of any list, or any non-top card in a
  // list short enough that no scroll is possible) promote so the overlay
  // opens at its full preferred height instead of shrinking.
  const promotedSourceId = browserOverlayOpen ? selectedSourceId : null

  const VISIBLE_CARD_COUNT = 6

  const displayedSourceCards = useMemo(() => {
    if (!promotedSourceId) return filteredSourceCards
    const idx = filteredSourceCards.findIndex(c => c.source.id === promotedSourceId)
    if (idx <= 0) return filteredSourceCards

    const total = filteredSourceCards.length
    const maxScroll = Math.max(0, total - VISIBLE_CARD_COUNT)
    if (idx <= maxScroll) return filteredSourceCards

    const promoted = filteredSourceCards[idx]
    return [promoted, ...filteredSourceCards.slice(0, idx), ...filteredSourceCards.slice(idx + 1)]
  }, [filteredSourceCards, promotedSourceId])

  // Card callbacks: one stable object (so memoized cards don't re-render
  // because a handler was re-created), delegating to the latest closures.
  const cardActionsImplRef = useRef<SourceCardActions | null>(null)
  cardActionsImplRef.current = {
    registerRef: (sourceId, el) => { cardRefs.current[sourceId] = el },
    select: (sourceId) => selectSource(sourceId),
    toggleEnabled: (sourceId) => { selectSource(sourceId); toggleSourceEnabled(sourceId) },
    resetText: (sourceId) => { selectSource(sourceId); resetVerifyText(sourceId) },
    setText: (sourceId, text) => setVerifyText(sourceId, text),
    toggleTag: (sourceId, tag) => {
      selectSource(sourceId)
      if (!effectivePdfId || !results[sourceId]) return
      pendingScrollCardIdRef.current = sourceId
      useVerificationStore.getState().toggleTag(effectivePdfId, sourceId, tag)
    },
    cycleDecision: (sourceId) => {
      selectSource(sourceId)
      if (!effectivePdfId) return
      pendingScrollCardIdRef.current = sourceId
      useVerificationStore.getState().cycleDecisionTag(effectivePdfId, sourceId)
    },
    dragStart: onDragStart,
    dragOver: onDragOver,
    drop: onDrop,
    dragEnd: onDragEnd,
    autoResize,
  }
  const cardActions = useMemo<SourceCardActions>(() => {
    const impl = () => cardActionsImplRef.current!
    return {
      registerRef: (...a) => impl().registerRef(...a),
      select: (...a) => impl().select(...a),
      toggleEnabled: (...a) => impl().toggleEnabled(...a),
      resetText: (...a) => impl().resetText(...a),
      setText: (...a) => impl().setText(...a),
      toggleTag: (...a) => impl().toggleTag(...a),
      cycleDecision: (...a) => impl().cycleDecision(...a),
      dragStart: (...a) => impl().dragStart(...a),
      dragOver: (...a) => impl().dragOver(...a),
      drop: (...a) => impl().drop(...a),
      dragEnd: () => impl().dragEnd(),
      autoResize: (...a) => impl().autoResize(...a),
    }
  }, [])

  // Find-in-page (Ctrl+F) state for the overlay webview
  const [findBarOpen, setFindBarOpen] = useState(false)
  const [findFocusTick, setFindFocusTick] = useState(0)
  const [findQuery, setFindQuery] = useState('')
  const [findActive, setFindActive] = useState(0)
  const [findTotal, setFindTotal] = useState(0)
  const findInputRef = useRef<HTMLInputElement | null>(null)
  const findBarOpenRef = useRef(false)
  useEffect(() => { findBarOpenRef.current = findBarOpen }, [findBarOpen])

  // --- Scholar scan ---
  const scholarStatus = useScholarScanStore(s => s.status)
  const scholarCaptchaUrl = useScholarScanStore(s => s.captchaUrl)
  const scholarCompletedPdfId = useScholarScanStore(s => s.completedPdfId)
  const scholarCompletionSequence = useScholarScanStore(s => s.completionSequence)

  // A source's verification crashed in the backend: its card was restored
  // (see verify_source_failed); tell the user so they can re-run it.
  const lastSourceFailure = useVerificationStore(s => s.lastSourceFailure)
  useEffect(() => {
    if (!lastSourceFailure) return
    pendingSingleSourceGsRef.current.delete(lastSourceFailure.sourceId)
    cancelScheduledScholarStart(lastSourceFailure.sourceId)
    const source = (sourcesByPdf[lastSourceFailure.pdfId] ?? []).find(s => s.id === lastSourceFailure.sourceId)
    if (verifyToastTimerRef.current) clearTimeout(verifyToastTimerRef.current)
    setVerifyToast(t('verification.sourceVerifyFailed', {
      ref: source?.ref_number ?? '?',
      error: lastSourceFailure.message,
    }))
    verifyToastTimerRef.current = setTimeout(() => setVerifyToast(null), VERIFY_TOAST_DURATION_MS)
  }, [lastSourceFailure?.seq, cancelScheduledScholarStart])

  // Show each deferred verification-complete toast only after the Scholar
  // scan for that same PDF has finished (including an empty scan queue).
  useEffect(() => {
    if (!scholarCompletedPdfId || scholarCompletionSequence === 0) return
    const name = deferredToastNamesRef.current.get(scholarCompletedPdfId)
    if (!name) return
    deferredToastNamesRef.current.delete(scholarCompletedPdfId)
    if (verifyToastTimerRef.current) clearTimeout(verifyToastTimerRef.current)
    setVerifyToast(t('verification.verificationComplete', { name }))
    verifyToastTimerRef.current = setTimeout(() => setVerifyToast(null), VERIFY_TOAST_DURATION_MS)
  }, [scholarCompletedPdfId, scholarCompletionSequence, t])

  // Wire the hidden webview to the scanner via callback ref
  const scholarScanWebviewRef = useCallback((node: any) => {
    scholarScanner.setWebview(node)
  }, [])

  // Keep overlay webview ref in sync with the scanner, clearing it when the
  // overlay unmounts so the scanner never tries to run JS on a detached view.
  useEffect(() => {
    scholarScanner.setOverlayWebview(browserOverlayOpen ? browserWebviewRef.current : null)
  }, [browserOverlayOpen, browserOverlayUrl])

  useEffect(() => () => {
    scholarScanner.setOverlayWebview(null)
  }, [])

  // Register close-overlay function for auto-close after CAPTCHA
  useEffect(() => {
    useScholarScanStore.getState().setCloseOverlayFn(() => {
      closeOverlay()
    })
    return () => useScholarScanStore.getState().setCloseOverlayFn(null)
  }, [])

  // When CAPTCHA is detected, open the overlay with the CAPTCHA URL.
  // Height is handled by getOverlayPreferredHeight, which returns the full
  // max during CAPTCHA so the reCAPTCHA grid is fully visible.
  useEffect(() => {
    if (scholarStatus === 'captcha' && scholarCaptchaUrl) {
      openOverlayWithUrl(scholarCaptchaUrl)
    }
  }, [scholarStatus, scholarCaptchaUrl])

  // Manual Resume: confirm the overlay is on a Scholar results page before
  // resuming, so an accidental click on the still-visible CAPTCHA page does
  // not advance the queue with empty results. If the overlay is unreachable,
  // we still resume — the scanner will fall back to the hidden webview.
  const handleResumeClick = useCallback(async () => {
    const view = browserWebviewRef.current
    const showSolveFirstToast = (): void => {
      if (verifyToastTimerRef.current) clearTimeout(verifyToastTimerRef.current)
      setVerifyToast(t('verification.scholarSolveFirst'))
      verifyToastTimerRef.current = setTimeout(() => setVerifyToast(null), VERIFY_TOAST_DURATION_MS)
    }
    let preExtracted: ScholarPageProbeResult['results'] = null
    if (view) {
      try {
        const state: ScholarPageProbeResult | null = await view.executeJavaScript(PROBE_PAGE_STATE_SCRIPT)
        const ready = state?.ready === 'complete' || state?.ready === 'interactive'
        if (!state || state.hasCaptcha || !state.hasResults || !ready) {
          showSolveFirstToast()
          return
        }
        if (Array.isArray(state.results)) {
          preExtracted = state.results
        }
      } catch (err) {
        // Overlay not responsive — proceed; the scanner's fallback handles it.
        // Logged so this path leaves a breadcrumb if it ever misbehaves.
        console.warn('[Scholar] Resume probe failed; proceeding to scanner fallback:', err)
      }
    }
    useScholarScanStore.getState().resumeAfterCaptcha(preExtracted ?? undefined)
  }, [t])

  // Auto-resume: detect when overlay navigates to a Scholar results page (CAPTCHA solved)
  useEffect(() => {
    if (scholarStatus !== 'captcha') return
    if (!browserOverlayOpen) return
    const view = browserWebviewRef.current
    if (!view) return

    let resumed = false
    let cancelled = false
    let probing = false
    let pendingProbe = false

    const checkCaptchaSolved = async (): Promise<void> => {
      if (resumed || cancelled) return
      if (probing) {
        pendingProbe = true
        return
      }
      probing = true
      try {
        // Fast synchronous URL pre-check avoids unnecessary DevTools RPCs
        // while the overlay is still on sorry.google.com or sign-in pages.
        const knownUrl = typeof view.getURL === 'function' ? view.getURL() : ''
        if (knownUrl && !isScholarHostUrl(knownUrl)) return

        // Require a POSITIVE signal that the results page has rendered, not
        // merely the absence of a CAPTCHA element. Otherwise an in-flight
        // navigation (empty document) reads as "solved" and we auto-resume
        // while the webview is still loading the CAPTCHA page. Also extracts
        // results in the same pass so resumeAfterCaptcha() closes the overlay
        // immediately without a second executeJavaScript round-trip.
        const state: ScholarPageProbeResult | null = await view.executeJavaScript(PROBE_PAGE_STATE_SCRIPT)
        if (resumed || cancelled) return
        const url = typeof state?.url === 'string' && state.url ? state.url : knownUrl
        if (!isScholarHostUrl(url)) return
        if (!state || state.hasCaptcha || !state.hasResults) return
        if (state.ready !== 'complete' && state.ready !== 'interactive') return
        if (!Array.isArray(state.results)) return

        // console.log('[Scholar] CAPTCHA solved detected, auto-resuming')
        resumed = true
        useScholarScanStore.getState().resumeAfterCaptcha(state.results)
      } catch {
        // webview might not be ready
      } finally {
        probing = false
        if (pendingProbe && !resumed && !cancelled) {
          pendingProbe = false
          void checkCaptchaSolved()
        }
      }
    }

    // Timers are tracked and cleared on cleanup; they used to outlive the
    // effect and probe a torn-down webview.
    const timers = new Set<ReturnType<typeof setTimeout>>()
    // Scholar's results are server-rendered HTML, so dom-ready (DOMContentLoaded)
    // and did-stop-loading can probe immediately instead of waiting out slow
    // subresources + a 350ms settle delay.
    const onDomOrLoad = (): void => {
      void checkCaptchaSolved()
    }
    const onNavigate = (): void => {
      const timer = setTimeout(() => {
        timers.delete(timer)
        void checkCaptchaSolved()
      }, 150)
      timers.add(timer)
    }

    view.addEventListener('dom-ready', onDomOrLoad)
    view.addEventListener('did-stop-loading', onDomOrLoad)
    view.addEventListener('did-navigate', onNavigate)
    view.addEventListener('did-navigate-in-page', onDomOrLoad)
    return () => {
      cancelled = true
      timers.forEach(clearTimeout)
      timers.clear()
      try {
        view.removeEventListener('dom-ready', onDomOrLoad)
        view.removeEventListener('did-stop-loading', onDomOrLoad)
        view.removeEventListener('did-navigate', onNavigate)
        view.removeEventListener('did-navigate-in-page', onDomOrLoad)
      } catch {}
    }
  }, [scholarStatus, browserOverlayOpen])

  const selectedSearchText = useMemo(() => {
    if (!selectedSourceId) return ''
    const text = verifyTexts[selectedSourceId] ?? sanitizeSourceText(currentSource?.text ?? '')
    return sanitizeSourceTextForSearch(text)
  }, [selectedSourceId, verifyTexts, currentSource])

  // Titles parsed from each source's raw source text via the NER extractor.
  // Keyed by `${sourceId}::${rawText}` so edits to the source text trigger a
  // re-extraction instead of returning a stale cached title.
  const [parsedTitles, setParsedTitles] = useState<Record<string, string>>({})

  useEffect(() => {
    if (!selectedSourceId) return
    const rawText = verifyTexts[selectedSourceId] ?? sanitizeSourceText(currentSource?.text ?? '')
    if (!rawText.trim()) return
    const key = `${selectedSourceId}::${rawText}`
    if (parsedTitles[key] !== undefined) return
    let cancelled = false
    // Debounced like ParsingPage: typing in the selected card used to fire
    // one NER request per keystroke.
    const timer = setTimeout(async () => {
      try {
        const parsed = await api.extractFields(rawText, true)
        if (cancelled) return
        setParsedTitles(prev => {
          const next = { ...prev, [key]: parsed?.title?.trim() ?? '' }
          const keys = Object.keys(next)
          if (keys.length > 500) delete next[keys[0]]
          return next
        })
      } catch {
        if (cancelled) return
        setParsedTitles(prev => {
          const next = { ...prev, [key]: '' }
          const keys = Object.keys(next)
          if (keys.length > 500) delete next[keys[0]]
          return next
        })
      }
    }, PARSE_FIELD_DEBOUNCE_MS)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [selectedSourceId, verifyTexts, currentSource, parsedTitles])

  const selectedParsedTitle = useMemo(() => {
    if (!selectedSourceId) return ''
    const rawText = verifyTexts[selectedSourceId] ?? sanitizeSourceText(currentSource?.text ?? '')
    const key = `${selectedSourceId}::${rawText}`
    return parsedTitles[key] ?? ''
  }, [selectedSourceId, verifyTexts, currentSource, parsedTitles])

  // External searches (Google Scholar / Google Search / DB result links) use
  // the title parsed from the raw source text — falling back to the raw
  // source text itself when no parsed title is available yet.
  const selectedTitleOrText = useMemo(() => {
    const title = selectedParsedTitle.trim()
    if (title) return sanitizeSourceTextForSearch(title)
    return selectedSearchText
  }, [selectedParsedTitle, selectedSearchText])

  // The true max is driven purely by the panel's usable height so the overlay
  // never collapses to its min when the selected card sits near the bottom of
  // the list (scroll-to-top can't always lift it to the top when the list has
  // insufficient scrollable room below the card).
  // True while the Verification tab is the one on screen (App keeps every
  // page mounted and hides inactive ones with display:none).
  function isVerificationTabVisible(): boolean {
    const el = verifyCenterRef.current
    return !!el && el.getClientRects().length > 0
  }

  function getOverlayMaxHeight(): number {
    const minHeight = 220
    const topMargin = 80
    const rawHeight = verifyCenterRef.current?.clientHeight
    const panelHeight = rawHeight && rawHeight > 0 ? rawHeight : window.innerHeight
    return Math.max(minHeight, panelHeight - topMargin)
  }

  // Preferred opening height: try to leave the selected card visible above the
  // overlay. In the happy path, scrollSelectedCardToTop lifts the card to near
  // the top of the panel, so `preferred` is large (close to maxHeight). The
  // edge cases — filtered-list mismatch in the re-sort heuristic, or a list
  // too short to scroll the card to the top — would otherwise produce a tiny
  // preferred value; in those cases we give up on card-visibility and fall
  // back to maxHeight so the overlay is still usable.
  function getOverlayPreferredHeight(): number {
    const maxHeight = getOverlayMaxHeight()
    // During a Scholar CAPTCHA the reCAPTCHA grid is taller than the card-aware
    // preferred size, and the user isn't focused on any specific card —
    // always open at the full max so the whole challenge is visible.
    if (useScholarScanStore.getState().status === 'captcha') return maxHeight
    const centerEl = verifyCenterRef.current
    if (!centerEl || !selectedSourceId) return maxHeight

    const cardEl = cardRefs.current[selectedSourceId]
    if (!cardEl) return maxHeight

    const panelRect = centerEl.getBoundingClientRect()
    const cardRect = cardEl.getBoundingClientRect()
    const cardBottomFromPanelTop = cardRect.bottom - panelRect.top + 8
    const panelHeight = centerEl.clientHeight

    // Card out of view — card-aware sizing is meaningless.
    if (cardBottomFromPanelTop <= 0 || cardBottomFromPanelTop >= panelHeight) {
      return maxHeight
    }

    const preferred = panelHeight - cardBottomFromPanelTop
    // If the card ends up in the bottom half of the panel, the scroll-to-top
    // mitigation didn't land — falling back to maxHeight covers the card but
    // keeps the overlay usable instead of opening it at e.g. 40px.
    if (preferred < maxHeight / 2) return maxHeight
    return Math.min(maxHeight, preferred)
  }

  const scrollToCardRef = useRef<((id: string, behavior?: ScrollBehavior, align?: 'center' | 'start') => void) | null>(null)

  const scrollSelectedCardToTop = useCallback((behavior: ScrollBehavior = 'auto') => {
    if (!selectedSourceId) return
    if (scrollToCardRef.current) {
      scrollToCardRef.current(selectedSourceId, behavior, 'start')
      return
    }
    const listEl = cardListRef.current
    const cardEl = cardRefs.current[selectedSourceId]
    if (!cardEl) return

    if (!listEl || !listEl.contains(cardEl)) {
      cardEl.scrollIntoView({ behavior, block: 'start', inline: 'nearest' })
      return
    }

    const listRect = listEl.getBoundingClientRect()
    const cardRect = cardEl.getBoundingClientRect()
    const nextTop = Math.max(0, listEl.scrollTop + (cardRect.top - listRect.top) - 2)
    listEl.scrollTo({ top: nextTop, behavior })
  }, [selectedSourceId])

  const scrollCardIntoView = useCallback((id: string, behavior: ScrollBehavior = 'smooth') => {
    if (scrollToCardRef.current) {
      scrollToCardRef.current(id, behavior, 'center')
      return
    }
    const listEl = cardListRef.current
    const cardEl = cardRefs.current[id]
    if (!cardEl) return
    if (!listEl || !listEl.contains(cardEl)) {
      cardEl.scrollIntoView({ behavior, block: 'nearest', inline: 'nearest' })
      return
    }
    const listRect = listEl.getBoundingClientRect()
    const cardRect = cardEl.getBoundingClientRect()
    if (cardRect.top >= listRect.top && cardRect.bottom <= listRect.bottom) return
    const nextTop = listEl.scrollTop + (cardRect.top - listRect.top) - (listEl.clientHeight - cardEl.offsetHeight) / 2
    listEl.scrollTo({ top: Math.max(0, nextTop), behavior })
  }, [])

  // After a status-changing action or filter reset updates the displayed list,
  // scroll the target card into view once it appears in filteredSourceCards.
  // Keeping the pending ID until the rAF fires ensures rapid WebSocket updates
  // cannot cancel and drop the pending scroll.
  useEffect(() => {
    const id = pendingScrollCardIdRef.current
    if (!id) return
    if (!filteredSourceCards.some(c => c.source.id === id)) return
    const raf = requestAnimationFrame(() => {
      if (pendingScrollCardIdRef.current !== id) return
      pendingScrollCardIdRef.current = null
      scrollCardIntoView(id, 'smooth')
    })
    return () => cancelAnimationFrame(raf)
  }, [filteredSourceCards, scrollCardIntoView])

  // Cross-PDF jump (right-click on PDF row, or clicking a [ref] chip in the
  // Scholar scan banner while API verification has already moved to another PDF):
  // after selectPdf swaps the source list, select the target source and scroll
  // its card into view (works even when virtualized). Runs directly on commit
  // (after VirtualizedSourceList's useLayoutEffect registered scrollToCardRef)
  // so rapid WebSocket ticks cannot repeatedly cancel a pending rAF.
  useEffect(() => {
    const pending = pendingJumpRef.current
    if (!pending) return
    if (pending.pdfId !== effectivePdfId) return
    if (!filteredSourceCards.some(c => c.source.id === pending.sourceId)) return
    pendingJumpRef.current = null
    useVerificationStore.getState().selectSource(pending.sourceId)
    scrollCardIntoView(pending.sourceId, 'smooth')
  }, [effectivePdfId, filteredSourceCards, scrollCardIntoView])

  const jumpToSource = useCallback((targetPdfId: string, targetSourceId: string) => {
    let filterCleared = false
    if (hideValid) {
      const targetPdfResults = useVerificationStore.getState().resultsByPdf[targetPdfId]
      const targetHasResults = targetPdfId === effectivePdfId
        ? hasFilterableResults
        : hasSettledDecisions(pdfOverview[targetPdfId]) || Boolean(targetPdfResults && Object.keys(targetPdfResults).length > 0)
      const targetResult = targetPdfResults?.[targetSourceId]
      const hiddenByValidFilter =
        targetHasResults && (!targetResult || effectiveDecisionTag(targetResult) === 'valid')
      const missingOnCurrentPdf =
        targetPdfId === effectivePdfId && !filteredSourceCards.some(c => c.source.id === targetSourceId)
      if (hiddenByValidFilter || missingOnCurrentPdf) {
        setHideValid(false)
        filterCleared = true
      }
    }
    if (cardSearchQuery.trim()) {
      setCardSearchQuery('')
      filterCleared = true
    }

    if (targetPdfId === effectivePdfId) {
      pendingJumpRef.current = null
      useVerificationStore.getState().selectSource(targetSourceId)
      if (filterCleared || !filteredSourceCards.some(c => c.source.id === targetSourceId)) {
        pendingScrollCardIdRef.current = targetSourceId
      } else {
        scrollCardIntoView(targetSourceId, 'smooth')
      }
      return
    }

    // Cross-PDF jump: switch visible PDF without interrupting any running
    // API verification or Scholar scan; pendingJumpRef handles selection + scroll.
    pendingScrollCardIdRef.current = null
    pendingJumpRef.current = { pdfId: targetPdfId, sourceId: targetSourceId }
    selectPdf(targetPdfId)
  }, [effectivePdfId, hideValid, hasFilterableResults, pdfOverview, cardSearchQuery, filteredSourceCards, selectPdf, scrollCardIntoView])

  function alignOverlayToSelectedCard() {
    if (!isVerificationTabVisible()) {
      if (useScholarScanStore.getState().status === 'captcha') {
        pendingCaptchaExpandRef.current = true
      }
      return
    }
    if (!selectedSourceId || useScholarScanStore.getState().status === 'captcha') {
      // Still size the overlay to its max even when no card is selected
      // (e.g. Scholar CAPTCHA opens the overlay mid-scan).
      pendingCaptchaExpandRef.current = false
      window.requestAnimationFrame(() => {
        if (isVerificationTabVisible()) {
          setBrowserOverlayHeight(getOverlayMaxHeight())
        }
      })
      return
    }
    scrollSelectedCardToTop('auto')

    window.requestAnimationFrame(() => {
      if (isVerificationTabVisible()) {
        setBrowserOverlayHeight(getOverlayPreferredHeight())
      }
    })
  }

  function openOverlayWithUrl(url: string) {
    // Re-opening the URL that is already set doesn't change the `src` prop,
    // so React wouldn't navigate. Navigate explicitly, so the page shown
    // matches the URL bar again after the user browsed away.
    if (browserOverlayOpen && url === browserOverlayUrl) {
      void browserWebviewRef.current?.loadURL?.(url)?.catch?.(() => {})
    }
    const isCaptcha = useScholarScanStore.getState().status === 'captcha'
    if (isCaptcha || !selectedSourceId) {
      if (isVerificationTabVisible()) {
        pendingCaptchaExpandRef.current = false
        setBrowserOverlayHeight(getOverlayMaxHeight())
      } else if (isCaptcha) {
        pendingCaptchaExpandRef.current = true
      }
    }
    setBrowserOverlayUrl(url)
    setBrowserCurrentUrl(url)
    setBrowserOverlayOpen(true)
    window.requestAnimationFrame(() => alignOverlayToSelectedCard())
  }

  function closeOverlay() {
    setBrowserOverlayOpen(false)
  }

  function openScholarOverlay() {
    // Prefer the backend-provided URL (built from NER-extracted title) to
    // avoid the race where the frontend hasn't finished NER extraction yet.
    const backendUrl = currentResult?.scholar_url
    const url = backendUrl
      || (selectedTitleOrText ? buildSearchUrl(selectedTitleOrText) : 'https://scholar.google.com/')
    openOverlayWithUrl(url)
  }

  function openGoogleOverlay() {
    const backendUrl = currentResult?.google_url
    const url = backendUrl
      || (selectedTitleOrText ? googleSearchUrl(selectedTitleOrText) : 'https://www.google.com/')
    openOverlayWithUrl(url)
  }

  function closeBrowserOverlay() {
    closeOverlay()
  }

  const runFindInPage = useCallback((text: string, opts?: { findNext?: boolean; forward?: boolean }) => {
    const view = browserWebviewRef.current
    if (!view) return
    if (!text) {
      try { view.stopFindInPage?.('clearSelection') } catch { /* ignore */ }
      setFindActive(0)
      setFindTotal(0)
      return
    }
    const forward = opts?.forward ?? true
    try {
      // A new search (findNext: false) activates and scrolls to the first
      // match on its own with WebView2's Find API. Electron needed a second
      // findNext:true call here, which would now skip to match #2.
      view.findInPage?.(text, { findNext: Boolean(opts?.findNext), forward })
    } catch {
      // ignore find errors
    }
  }, [])

  const openFindBar = useCallback(() => {
    findBarOpenRef.current = true
    setFindBarOpen(true)
    setFindFocusTick(t => t + 1)
    hostAPI.focusMain()
  }, [])

  useEffect(() => {
    browserWebviewRef.current?.syncBounds?.()
    if (!findBarOpen) return
    const focusInput = () => {
      const input = findInputRef.current
      if (!input) return
      input.focus()
      input.select()
    }
    focusInput()
    const raf = requestAnimationFrame(() => {
      if (findBarOpenRef.current && document.activeElement !== findInputRef.current) {
        focusInput()
      }
    })
    return () => cancelAnimationFrame(raf)
  }, [findBarOpen, findFocusTick])

  const closeFindBar = useCallback(() => {
    findBarOpenRef.current = false
    setFindBarOpen(false)
    setFindQuery('')
    setFindActive(0)
    setFindTotal(0)
    const view = browserWebviewRef.current
    try { view?.stopFindInPage?.('clearSelection') } catch { /* ignore */ }
  }, [])

  const navigateFind = useCallback((forward: boolean) => {
    if (!findQuery) return
    runFindInPage(findQuery, { findNext: true, forward })
  }, [findQuery, runFindInPage])

  function syncBrowserNavState() {
    const view = browserWebviewRef.current
    if (!view) {
      setBrowserCanGoBack(false)
      setBrowserCanGoForward(false)
      setBrowserCurrentUrl(browserOverlayUrl)
      return
    }
    try {
      setBrowserCanGoBack(Boolean(view.canGoBack?.()))
      setBrowserCanGoForward(Boolean(view.canGoForward?.()))
      const url = view.getURL?.()
      if (typeof url === 'string' && url) setBrowserCurrentUrl(url)
    } catch {
      setBrowserCanGoBack(false)
      setBrowserCanGoForward(false)
    }
  }

  const clampBrowserZoom = useCallback((nextZoom: number): number => {
    return Math.min(MAX_BROWSER_ZOOM, Math.max(MIN_BROWSER_ZOOM, nextZoom))
  }, [])

  const syncBrowserZoomState = useCallback(() => {
    const view = browserWebviewRef.current
    if (!view) {
      browserZoomFactorRef.current = 1
      setBrowserZoomFactor(1)
      return
    }
    try {
      const maybeZoom = view.getZoomFactor?.()
      if (typeof maybeZoom === 'number') {
        const clamped = clampBrowserZoom(maybeZoom)
        browserZoomFactorRef.current = clamped
        setBrowserZoomFactor(clamped)
        return
      }
      if (maybeZoom && typeof maybeZoom.then === 'function') {
        void maybeZoom
          .then((zoom: number) => {
            const clamped = clampBrowserZoom(zoom)
            browserZoomFactorRef.current = clamped
            setBrowserZoomFactor(clamped)
          })
          .catch(() => {})
      }
    } catch {
      // ignore webview zoom state errors
    }
  }, [clampBrowserZoom])

  const applyBrowserZoom = useCallback((nextZoom: number) => {
    const clamped = clampBrowserZoom(nextZoom)
    const view = browserWebviewRef.current
    try {
      view?.setZoomFactor?.(clamped)
    } catch {
      // ignore webview zoom errors
    }
    browserZoomFactorRef.current = clamped
    setBrowserZoomFactor(clamped)
  }, [clampBrowserZoom])

  const zoomBrowserIn = useCallback(() => {
    applyBrowserZoom(browserZoomFactorRef.current * BROWSER_ZOOM_STEP)
  }, [applyBrowserZoom])

  const zoomBrowserOut = useCallback(() => {
    applyBrowserZoom(browserZoomFactorRef.current / BROWSER_ZOOM_STEP)
  }, [applyBrowserZoom])

  const resetBrowserZoom = useCallback(() => {
    applyBrowserZoom(1)
  }, [applyBrowserZoom])

  function goBrowserBack() {
    const view = browserWebviewRef.current
    if (!view) return
    try {
      if (view.canGoBack?.()) view.goBack()
      syncBrowserNavState()
    } catch {
      // ignore webview navigation errors
    }
  }

  function goBrowserForward() {
    const view = browserWebviewRef.current
    if (!view) return
    try {
      if (view.canGoForward?.()) view.goForward()
      syncBrowserNavState()
    } catch {
      // ignore webview navigation errors
    }
  }

  function reloadBrowserView() {
    const view = browserWebviewRef.current
    if (!view) return
    try {
      view.reload?.()
    } catch {
      // ignore webview navigation errors
    }
  }

  function clampOverlayHeight(nextHeight: number): number {
    // Floor = actual chrome above the webview (resizer + header + optional
    // CAPTCHA banner). Measured from the DOM so it stays correct when the
    // banner appears/disappears, with a 40px fallback for the first render.
    const overlayEl = browserOverlayRef.current
    const webviewWrap = overlayEl?.querySelector<HTMLElement>(`.${styles['scholar-overlay-webview-wrap']}`)
    const minHeight = webviewWrap?.offsetTop ?? 40
    const maxHeight = getOverlayMaxHeight()
    return Math.min(maxHeight, Math.max(minHeight, nextHeight))
  }

  function startOverlayResize(e: React.MouseEvent<HTMLDivElement>) {
    e.preventDefault()
    overlayResizeStartRef.current = { y: e.clientY, height: browserOverlayHeight }
    setOverlayResizing(true)
  }

  function maximizeOverlay() {
    // Use the same card-aware sizing as the initial open: normally leaves the
    // selected card visible above the overlay, and short-circuits to full max
    // during CAPTCHA or when no card is focused.
    scrollSelectedCardToTop('auto')
    window.requestAnimationFrame(() => {
      setBrowserOverlayHeight(getOverlayPreferredHeight())
    })
  }

  // "Collapsed" = user has dragged the overlay down to just the chrome strip,
  // so the webview area is effectively gone. Chrome height is resizer + header
  // (+ optional captcha banner); measured in useLayoutEffect rather than
  // during render to avoid synchronous layout reflow on every render.
  const [overlayChromeHeight, setOverlayChromeHeight] = useState(66)
  useLayoutEffect(() => {
    if (!browserOverlayOpen) return
    const fallback = scholarStatus === 'captcha' ? 96 : 66
    const overlayEl = browserOverlayRef.current
    const webviewWrap = overlayEl?.querySelector<HTMLElement>(`.${styles['scholar-overlay-webview-wrap']}`)
    const measured = webviewWrap?.offsetTop
    setOverlayChromeHeight(measured && measured > 0 ? measured : fallback)
  }, [browserOverlayOpen, scholarStatus])
  const isOverlayCollapsed = browserOverlayHeight - overlayChromeHeight < 40

  useEffect(() => {
    if (!browserOverlayOpen) return
    alignOverlayToSelectedCard()
  }, [browserOverlayOpen, selectedSourceId])

  useEffect(() => {
    if (!browserOverlayOpen) return
    const panel = verifyCenterRef.current
    if (!panel) return
    prevPanelHeightRef.current = panel.clientHeight
    // Track the panel's actual height (catches window resizes AND any layout
    // change that resizes verify-center) and translate it into an overlay
    // height that keeps the gap above the overlay constant — so growing the
    // window grows the overlay instead of leaving it stuck at the old size.
    const ro = new ResizeObserver(() => {
      const newPanelHeight = panel.clientHeight
      // Hidden tab (display:none) reports 0. Ignore it: clamping against it
      // shrank the overlay to the 220 px floor, and a remembered 0 then
      // disabled the gap-preserving restore when the tab came back.
      if (newPanelHeight === 0) return
      const oldPanelHeight = prevPanelHeightRef.current
      prevPanelHeightRef.current = newPanelHeight
      if (pendingCaptchaExpandRef.current) {
        pendingCaptchaExpandRef.current = false
        setBrowserOverlayHeight(getOverlayMaxHeight())
        return
      }
      if (!oldPanelHeight) {
        setBrowserOverlayHeight(getOverlayPreferredHeight())
        return
      }
      setBrowserOverlayHeight((h) => {
        if (oldPanelHeight !== newPanelHeight) {
          const gap = oldPanelHeight - h
          return clampOverlayHeight(newPanelHeight - gap)
        }
        return clampOverlayHeight(h)
      })
    })
    ro.observe(panel)
    return () => ro.disconnect()
  }, [browserOverlayOpen])

  useEffect(() => {
    if (!browserOverlayOpen) return
    // Don't force-close during a Scholar CAPTCHA — the scan isn't tied to
    // the currently selected card, so selectedSourceId may legitimately be null.
    if (scholarStatus === 'captcha') return
    if (!selectedSourceId) closeOverlay()
  }, [browserOverlayOpen, selectedSourceId, scholarStatus])

  // On overlay close, a card that was promoted from the bottom region drops
  // back to its natural slot — which is below the fold for short-list /
  // bottom-of-list cards. Scroll it back into view so the user doesn't lose it.
  useEffect(() => {
    if (browserOverlayOpen) return
    const id = selectedSourceId
    if (!id) return
    const idx = filteredSourceCards.findIndex(c => c.source.id === id)
    if (idx <= 0) return
    const maxScroll = Math.max(0, filteredSourceCards.length - VISIBLE_CARD_COUNT)
    if (idx <= maxScroll) return
    const raf = requestAnimationFrame(() => {
      if (pendingJumpRef.current || pendingScrollCardIdRef.current) return
      if (useVerificationStore.getState().selectedSourceId !== id) return
      scrollCardIntoView(id, 'smooth')
    })
    return () => cancelAnimationFrame(raf)
  }, [browserOverlayOpen])

  useEffect(() => {
    if (!browserOverlayOpen) {
      setBrowserCanGoBack(false)
      setBrowserCanGoForward(false)
      browserZoomFactorRef.current = 1
      setBrowserZoomFactor(1)
      return
    }

    const view = browserWebviewRef.current
    if (!view) return

    const onViewStateChange = () => {
      syncBrowserNavState()
      syncBrowserZoomState()
    }

    // Keyboard shortcuts pressed while the guest page has focus are caught
    // natively by the host (WebView2 AcceleratorKeyPressed) and arrive here
    // as `guest-shortcut` events. Electron injected a script into every
    // guest page and relayed keys through console.log sentinels, which any
    // website could spoof. Ctrl+wheel zoom is native WebView2 zoom (clamped
    // by the host) and reported through `zoom-changed`. Mouse back/forward
    // buttons navigate the guest history natively.
    const onGuestShortcut = (event: any) => {
      switch (event?.action) {
        case 'zoom-in': zoomBrowserIn(); break
        case 'zoom-out': zoomBrowserOut(); break
        case 'zoom-reset': applyBrowserZoom(1); break
        case 'find': openFindBar(); break
        case 'escape':
          if (findBarOpenRef.current) closeFindBar()
          else closeBrowserOverlay()
          break
        case 'reload': reloadBrowserView(); break
        case 'back': goBrowserBack(); break
        case 'forward': goBrowserForward(); break
      }
    }

    const onZoomChanged = () => syncBrowserZoomState()

    const onFoundInPage = (event: any) => {
      const r = event?.result
      if (!r) return
      if (typeof r.matches === 'number') setFindTotal(r.matches)
      if (typeof r.activeMatchOrdinal === 'number') setFindActive(r.activeMatchOrdinal)
    }

    view.addEventListener('did-navigate', onViewStateChange)
    view.addEventListener('did-navigate-in-page', onViewStateChange)
    view.addEventListener('did-stop-loading', onViewStateChange)
    view.addEventListener('dom-ready', onViewStateChange)
    view.addEventListener('history-changed', onViewStateChange)
    view.addEventListener('guest-shortcut', onGuestShortcut)
    view.addEventListener('zoom-changed', onZoomChanged)
    view.addEventListener('found-in-page', onFoundInPage)

    onViewStateChange()

    return () => {
      view.removeEventListener('did-navigate', onViewStateChange)
      view.removeEventListener('did-navigate-in-page', onViewStateChange)
      view.removeEventListener('did-stop-loading', onViewStateChange)
      view.removeEventListener('dom-ready', onViewStateChange)
      view.removeEventListener('history-changed', onViewStateChange)
      view.removeEventListener('guest-shortcut', onGuestShortcut)
      view.removeEventListener('zoom-changed', onZoomChanged)
      view.removeEventListener('found-in-page', onFoundInPage)
    }
  }, [browserOverlayOpen, browserOverlayUrl, selectedSourceId, syncBrowserZoomState, zoomBrowserIn, zoomBrowserOut, applyBrowserZoom, openFindBar, closeFindBar])

  useEffect(() => {
    if (!browserOverlayOpen) return

    const onKeyDown = (e: KeyboardEvent) => {
      // The page stays mounted (display:none) while another tab is active;
      // don't steal Esc / F5 / Ctrl+F / Ctrl± from the Parsing or Settings tab.
      if (!isVerificationTabVisible()) return
      if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'f' || e.key === 'F')) {
        e.preventDefault()
        openFindBar()
        return
      }

      if (e.key === 'Escape') {
        e.preventDefault()
        if (findBarOpenRef.current) closeFindBar()
        else closeBrowserOverlay()
        return
      }

      if (e.key === 'F5') {
        e.preventDefault()
        reloadBrowserView()
        return
      }

      if (!(e.ctrlKey || e.metaKey) || e.altKey) return

      if (e.key === '+' || e.key === '=' || e.code === 'NumpadAdd') {
        e.preventDefault()
        zoomBrowserIn()
        return
      }

      if (e.key === '-' || e.key === '_' || e.code === 'NumpadSubtract') {
        e.preventDefault()
        zoomBrowserOut()
        return
      }

      if (e.key === '0' || e.code === 'Digit0' || e.code === 'Numpad0') {
        e.preventDefault()
        resetBrowserZoom()
      }
    }

    // Mouse thumb buttons: button 3 = back, button 4 = forward.
    // Events over the webview itself are captured by the guest process
    // (which natively navigates its own history — same outcome), so this
    // listener handles clicks over the header, banner, and surrounding chrome.
    const onMouseDown = (e: MouseEvent) => {
      if (!isVerificationTabVisible()) return
      if (e.button === 3) {
        e.preventDefault()
        goBrowserBack()
      } else if (e.button === 4) {
        e.preventDefault()
        goBrowserForward()
      }
    }

    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('mousedown', onMouseDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('mousedown', onMouseDown)
    }
  }, [browserOverlayOpen, zoomBrowserIn, zoomBrowserOut, resetBrowserZoom, openFindBar, closeFindBar])

  // Clear find state when overlay closes or navigates to a new URL.
  useEffect(() => {
    if (!browserOverlayOpen) {
      setFindBarOpen(false)
      setFindQuery('')
      setFindActive(0)
      setFindTotal(0)
    }
  }, [browserOverlayOpen])

  useEffect(() => {
    setFindActive(0)
    setFindTotal(0)
  }, [browserOverlayUrl])

  useEffect(() => {
    if (!browserOverlayOpen) return

    const overlay = browserOverlayRef.current

    const onWheel = (e: WheelEvent) => {
      if (!(e.ctrlKey || e.metaKey)) return
      if (overlay && !overlay.contains(e.target as Node)) return
      e.preventDefault()
      if (e.deltaY > 0) zoomBrowserOut()
      if (e.deltaY < 0) zoomBrowserIn()
    }

    // One window-level capture listener. The handler was also attached to
    // the overlay element, so every notch over the overlay chrome zoomed
    // twice.
    window.addEventListener('wheel', onWheel, { passive: false, capture: true })
    return () => {
      window.removeEventListener('wheel', onWheel, true)
    }
  }, [browserOverlayOpen, browserOverlayUrl, zoomBrowserIn, zoomBrowserOut])

  useEffect(() => {
    if (!overlayResizing) return

    const onMouseMove = (e: MouseEvent) => {
      const start = overlayResizeStartRef.current
      if (!start) return
      // A stray mousemove with no button pressed means we missed the mouseup
      // (e.g. release happened over the webview's guest process or outside
      // the window). Cancel the drag instead of letting it follow the cursor.
      if (e.buttons === 0) {
        setOverlayResizing(false)
        overlayResizeStartRef.current = null
        return
      }
      const delta = start.y - e.clientY
      setBrowserOverlayHeight(clampOverlayHeight(start.height + delta))
    }

    const stopResize = () => {
      setOverlayResizing(false)
      overlayResizeStartRef.current = null
    }

    window.addEventListener('mousemove', onMouseMove)
    window.addEventListener('mouseup', stopResize)
    window.addEventListener('blur', stopResize)

    return () => {
      window.removeEventListener('mousemove', onMouseMove)
      window.removeEventListener('mouseup', stopResize)
      window.removeEventListener('blur', stopResize)
    }
  }, [overlayResizing])

  const sortedPdfsRef = useRef(sortedPdfs)
  sortedPdfsRef.current = sortedPdfs
  const verifyCutoffIndexRef = useRef(verifyCutoffIndex)
  verifyCutoffIndexRef.current = verifyCutoffIndex

  useEffect(() => {
    if (!cutoffDragging) return

    const computeSlotFromY = (clientY: number): number => {
      const list = sortedPdfsRef.current
      const n = list.length
      if (n === 0) return 0
      for (let i = 0; i < n; i++) {
        const el = pdfItemRefs.current.get(list[i].id)
        if (!el) continue
        const r = el.getBoundingClientRect()
        if (clientY < r.top + r.height / 2) return i
      }
      return n
    }

    // Snapshot the visible order and switch to free mode on the first
    // movement that actually changes the cutoff slot, so a stray
    // mousedown that doesn't drag won't switch sort modes.
    let didFreeze = false
    const startCutoff = Math.min(verifyCutoffIndexRef.current, sortedPdfsRef.current.length)

    const onMouseMove = (e: MouseEvent) => {
      if (e.buttons === 0) {
        setCutoffDragging(false)
        return
      }
      const next = computeSlotFromY(e.clientY)
      if (!didFreeze && next !== startCutoff) {
        didFreeze = true
        useVerificationStore.getState().freezePdfOrder(sortedPdfsRef.current.map(p => p.id))
      }
      setVerifyCutoffIndex(next)
    }
    const stop = () => setCutoffDragging(false)

    window.addEventListener('mousemove', onMouseMove)
    window.addEventListener('mouseup', stop)
    window.addEventListener('blur', stop)
    return () => {
      window.removeEventListener('mousemove', onMouseMove)
      window.removeEventListener('mouseup', stop)
      window.removeEventListener('blur', stop)
    }
  }, [cutoffDragging, setVerifyCutoffIndex])

  // Re-sync native WebView2 occluder cutout whenever floating overlays toggle.
  useEffect(() => {
    if (!browserOverlayOpen) return
    browserWebviewRef.current?.syncBounds?.()
  }, [browserOverlayOpen, overlayResizing, sortOpen, verifyToast])

  return (
    <div className={styles['verify-page']}>
      {/* Verification completion toast */}
      {verifyToast && (
        <div className={styles['verify-toast']}>
          <span
            className={styles['verify-toast-inner']}
            data-webview-occluder=""
            onClick={() => setVerifyToast(null)}
          >
            {verifyToast}
          </span>
        </div>
      )}

      {/* Left Panel: PDF List */}
      <aside className={styles['verify-left']} onMouseDownCapture={() => browserOverlayOpen && closeBrowserOverlay()}>
        <div className={styles['panel-header']}>
          <h2 className={styles['panel-title']}>{t('verification.title')}</h2>
          <div className={styles['start-split']} ref={verifyAllMenuRef}>
            {(() => {
              const verifyAllBusy = isAnyVerifying || verifyAllActive || isAnyStarting
              const verifyAllStarting = !isAnyVerifying && (verifyAllActive || isAnyStarting)
              return (
                <>
                  <button
                    className={`${styles['start-btn']} ${!verifyAllBusy ? styles['start-btn-main'] : ''} ${verifyAllStarting ? styles['verify-btn-starting'] : ''}`}
                    onClick={() => handleStartOrCancel('all')}
                    disabled={pdfs.length === 0 || (!verifyAllBusy && Math.min(verifyCutoffIndex, sortedPdfs.length) === 0)}
                    aria-busy={verifyAllStarting || undefined}
                    title={verifyAllStarting ? t('verification.startingVerification') : undefined}
                  >
                    {isAnyVerifying ? (
                      <><span>&#x25A0;</span><span>{t('verification.stop')}</span></>
                    ) : verifyAllStarting ? (
                      <><span className={styles['verify-btn-spinner']} aria-hidden="true" /><span>{t('verification.stop')}</span></>
                    ) : (
                      <><span>&#x25B6;</span><span>{t('verification.verifyAll')}</span></>
                    )}
                  </button>
                  {!verifyAllBusy && (
                    <button
                      type="button"
                      className={`${styles['start-btn']} ${styles['start-btn-caret']}`}
                      onClick={() => setVerifyAllMenuOpen(o => !o)}
                      disabled={pdfs.length === 0 || Math.min(verifyCutoffIndex, sortedPdfs.length) === 0}
                      aria-haspopup="menu"
                      aria-expanded={verifyAllMenuOpen}
                      aria-label={t('verification.verifyAllMenu')}
                      title={t('verification.verifyAllMenu')}
                    >
                      {'▾'}
                    </button>
                  )}
                </>
              )
            })()}
            {verifyAllMenuOpen && (
              <ul className={styles['start-menu']} role="menu">
                <li role="none">
                  <button
                    type="button"
                    role="menuitem"
                    title={t('verification.verifyAllModes.nonValidHint')}
                    onClick={() => {
                      setVerifyAllMenuOpen(false)
                      void handleStartOrCancel('nonValid')
                    }}
                  >
                    {t('verification.verifyAllModes.nonValid')}
                  </button>
                </li>
              </ul>
            )}
          </div>
        </div>

        {pdfs.length > 0 && (
          <div className={styles['verify-sort-bar']}>
            <button className={`${styles['sort-btn']} ${styles['sort-btn-status']} ${pdfSortKey === 'status' ? styles['sort-active'] : ''}`} onClick={() => togglePdfSort('status')} title={t('verification.sort.byStatus')}>
              &#x25CF;{pdfSortKey === 'status' && <span className={styles['sort-arrow']}>{pdfSortAsc ? '\u2191' : '\u2193'}</span>}
            </button>
            <button className={`${styles['sort-btn']} ${pdfSortKey === 'name' ? styles['sort-active'] : ''}`} onClick={() => togglePdfSort('name')} title={t('verification.sort.byName')}>
              {t('verification.sort.name')}{pdfSortKey === 'name' && <span className={styles['sort-arrow']}>{pdfSortAsc ? '\u2191' : '\u2193'}</span>}
            </button>
            <span className={styles['sort-spacer']} aria-hidden="true" />
            <button className={`${styles['sort-btn']} ${pdfSortKey === 'free' ? styles['sort-active'] : ''}`} onClick={() => togglePdfSort('free')} title={t('verification.sort.byFree')}>
              {t('verification.sort.free')}
            </button>
            <span className={styles['sort-spacer']} aria-hidden="true" />
            {([
              { key: 'high',       color: STATUS_HEX.high,             titleKey: 'verification.sort.byHigh' },
              { key: 'medium',     color: STATUS_HEX.medium,           titleKey: 'verification.sort.byMedium' },
              { key: 'low',        color: STATUS_HEX.low,              titleKey: 'verification.sort.byLow' },
              { key: 'valid',      color: DECISION_HEX.validBorder,       titleKey: 'verification.sort.byValid' },
              { key: 'citation',   color: DECISION_HEX.citationBorder,    titleKey: 'verification.sort.byCitation' },
              { key: 'fabricated', color: DECISION_HEX.fabricatedBorder,  titleKey: 'verification.sort.byFabricated' },
            ] as const).map(({ key, color, titleKey }) => (
              <button
                key={key}
                className={`${styles['sort-btn']} ${pdfSortKey === key ? styles['sort-active'] : ''}`}
                onClick={() => togglePdfSort(key)}
                title={t(titleKey)}
              >
                <span className={styles['sort-swatch']} style={{ ['--swatch-color' as string]: color } as React.CSSProperties} aria-hidden="true" />
                {pdfSortKey === key && <span className={styles['sort-arrow']}>{pdfSortAsc ? '\u2191' : '\u2193'}</span>}
              </button>
            ))}
          </div>
        )}

        <div className={styles['verify-list']}>
          {pdfs.length === 0 ? (
            <div className={styles['empty-state']}>
              <p>{t('verification.noApprovedPdfs')}</p>
              <p className={styles['empty-sub']}>{t('verification.approveFirst')}</p>
            </div>
          ) : (() => {
            const effectiveCutoff = Math.min(verifyCutoffIndex, sortedPdfs.length)
            const renderDivider = () => (
              <div
                key="__verify-cutoff__"
                className={`${styles['verify-divider']} ${cutoffDragging ? styles['verify-divider-dragging'] : ''}`}
                onMouseDown={startCutoffDrag}
                title={t('verification.cutoff.dragHint')}
                role="separator"
                aria-orientation="horizontal"
              >
                <button
                  type="button"
                  className={styles['verify-divider-export']}
                  draggable={false}
                  onMouseDown={(e) => e.stopPropagation()}
                  onClick={(e) => { e.stopPropagation(); handleExportBatchVerificationReports() }}
                  disabled={exportingReport || isAnyVerifying || isAnyStarting || verifyAllActive}
                  title={t('verification.exportPdfBatch')}
                  aria-label={t('verification.exportPdfBatch')}
                >
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/>
                    <polyline points="7 10 12 15 17 10"/>
                    <line x1="12" y1="15" x2="12" y2="3"/>
                  </svg>
                </button>
                <span className={styles['verify-divider-line']} />
                <span className={styles['verify-divider-label']}>
                  {effectiveCutoff >= sortedPdfs.length
                    ? t('verification.cutoff.labelAll')
                    : t('verification.cutoff.labelPartial', { count: effectiveCutoff })}
                </span>
              </div>
            )
            const nodes: React.ReactNode[] = []
            sortedPdfs.forEach((pdf, i) => {
              if (i === effectiveCutoff) nodes.push(renderDivider())
              const summaryState = summaryStateByPdf[pdf.id]
              const pdfVerifying = isPdfVerifying(pdf.id)
              const hasPdfResults = pdfOverview[pdf.id]?.hasResults ?? false
              // displayCountsByPdf folds in priorResultsByPdf snapshots so
              // the pills update smoothly during a re-verify of an already-
              // (partly-)settled PDF: each completing source replaces its
              // snapshot with the new result rather than dragging the
              // totals to zero on optimistic in_progress and climbing back
              // up. For first-time verifies (no snapshot) it behaves
              // identically to the old summary-derived counts.
              const counts = displayCountsByPdf[pdf.id] ?? { high: 0, medium: 0, low: 0, valid: 0, citation: 0, fabricated: 0 }
              const dispHigh = counts.high
              const dispMedium = counts.medium
              const dispLow = counts.low
              const dispDecisionValid = counts.valid
              const dispDecisionCitation = counts.citation
              const dispDecisionFabricated = counts.fabricated
              nodes.push(
                <div
                  key={pdf.id}
                  ref={setPdfItemRef(pdf.id)}
                  className={`${styles['verify-item']} ${effectivePdfId === pdf.id ? styles['verify-selected'] : ''} ${pdfDropTargetIdx === i && pdfDragId !== null && pdfDragId !== pdf.id ? styles['verify-item-dragover'] : ''}`}
                  draggable
                  onDragStart={(e) => onPdfDragStart(e, pdf.id)}
                  onDragEnd={onPdfDragEnd}
                  onDragOver={(e) => onPdfDragOver(e, i)}
                  onDrop={(e) => onPdfDrop(e, i)}
                  onClick={() => selectPdf(pdf.id)}
                  onContextMenu={(e) => {
                    e.preventDefault()
                    if (!pdfVerifying) return
                    const verState = useVerificationStore.getState()
                    const pdfResults = verState.resultsByPdf[pdf.id] ?? {}
                    const order =
                      verState.sourceOrder[pdf.id]
                      ?? useSourcesStore.getState().sourcesByPdf[pdf.id]?.map(s => s.id)
                      ?? Object.keys(pdfResults)
                    const activeInProgress = order.find(id =>
                      pdfResults[id]?.status === 'in_progress'
                      && Boolean(verState.sourceProgress[id]?.started || verState.sourceProgress[id]?.currentDb),
                    )
                    const firstInProgress = activeInProgress
                      ?? order.find(id => pdfResults[id]?.status === 'in_progress')
                    if (!firstInProgress) return
                    jumpToSource(pdf.id, firstInProgress)
                  }}
                >
                  <div className={styles['verify-item-top']}>
                    {pdfVerifying ? (
                      <span className={`${styles['vi-status']} ${styles['vi-spin']}`}>&#x25CC;</span>
                    ) : hasPdfResults ? (
                      <span className={styles['vi-status']} style={{ color: STATUS_HEX.high }}>&#x2713;</span>
                    ) : (
                      <span className={styles['vi-status']} style={{ color: STATUS_HEX.neutral }}>&#x25CB;</span>
                    )}
                    <span className={styles['vi-name']}>{pdf.name}</span>
                    {(() => {
                      const pdfStarting = isPdfStarting(pdf.id)
                      const btnTitle = pdfVerifying
                        ? t('verification.stopVerification')
                        : pdfStarting
                          ? t('verification.startingVerification')
                          : t('verification.verifyThisPdf')
                      return (
                        <button
                          className={`${styles['vi-verify-btn']} ${pdfStarting ? styles['verify-btn-starting'] : ''}`}
                          draggable={false}
                          disabled={(isAnyVerifying || isAnyStarting || verifyAllActive) && !pdfVerifying && !pdfStarting}
                          aria-busy={pdfStarting || undefined}
                          onMouseDown={(e) => e.stopPropagation()}
                          onClick={(e) => { e.stopPropagation(); handleVerifyOrCancelPdf(pdf.id) }}
                          title={btnTitle}
                          aria-label={btnTitle}
                        >
                          {pdfVerifying ? (
                            '\u25A0'
                          ) : pdfStarting ? (
                            <span className={styles['verify-btn-spinner']} aria-hidden="true" />
                          ) : (
                            '\u25B6'
                          )}
                        </button>
                      )
                    })()}
                  </div>
                  {(summaryState !== undefined || hasPdfResults) && (
                    <div className={styles['verify-counts']}>
                      <span className={`${styles['vc']} ${styles['vc-high']}`}>{dispHigh}</span>
                      <span className={`${styles['vc']} ${styles['vc-medium']}`}>{dispMedium}</span>
                      <span className={`${styles['vc']} ${styles['vc-low']}`}>{dispLow}</span>
                      {hasPdfResults && (
                        <>
                          <span className={styles['vc-divider']} aria-hidden="true" />
                          <span className={`${styles['vc']} ${styles['vc-valid']}`}>{dispDecisionValid}</span>
                          <span className={`${styles['vc']} ${styles['vc-citation']}`}>{dispDecisionCitation}</span>
                          <span className={`${styles['vc']} ${styles['vc-fabricated']}`}>{dispDecisionFabricated}</span>
                        </>
                      )}
                    </div>
                  )}
                </div>
              )
            })
            if (effectiveCutoff >= sortedPdfs.length) nodes.push(renderDivider())
            return nodes
          })()}
        </div>
      </aside>

      {/* Center Panel: Source Card List */}
      <section className={styles['verify-center']} ref={verifyCenterRef}>
        {!effectivePdfId ? (
          <div className={styles['center-empty']}>
            <div className={styles['center-empty-icon']}>&#x25C9;</div>
            <p>{t('verification.selectPdf')}</p>
          </div>
        ) : orderedSources.length === 0 ? (
          <div className={styles['center-empty']}>
            <p>{t('verification.noSources')}</p>
          </div>
        ) : (
          <>
            {/* Toolbar */}
            <div className={styles['card-toolbar']} ref={cardToolbarRef}>
              <div className={styles['toolbar-left']}>
                {(() => {
                  const transition = getBulkEnableTransition(enabledCount, orderedSources.length, nonMuafCount)
                  const baseLabel = transition.label === 'disableAll'
                    ? t('verification.disableAll')
                    : transition.label === 'enableNonMuaf'
                      ? t('verification.enableNonMuaf', { count: nonMuafCount })
                      : t('verification.enableAll')
                  const btnLabel = isExclusionClassifying
                    ? `${baseLabel} — ${t('verification.classifyingExclusions')}`
                    : baseLabel
                  return (
                    <button
                      className={`${styles['toolbar-btn']} ${styles['toolbar-btn-enable-all']} ${isExclusionClassifying ? styles['toolbar-btn-enable-all-busy'] : ''}`}
                      onClick={() => {
                        if (!effectivePdfId) return
                        // 3-state cycle driven by the current effective enabled
                        // count. The "Only non-Excluded" branch clears every per-source
                        // override so computeExclusion's auto rules apply (sources
                        // matching the exclusion file or holding a non-DOI URL stay
                        // Muaf, the rest are enabled). When every source is auto-excluded
                        // (`nonMuafCount === 0`), clearing overrides from 0 would be a
                        // no-op, so getBulkEnableTransition jumps straight to enableAll.
                        if (transition.action === 'disableAll') {
                          setAllEnabled(effectivePdfId, false)
                        } else if (transition.action === 'clearOverrides') {
                          clearEnabledOverrides(effectivePdfId)
                        } else {
                          setAllEnabled(effectivePdfId, true)
                        }
                      }}
                      title={btnLabel}
                      aria-label={btnLabel}
                      aria-busy={isExclusionClassifying || undefined}
                    >
                      {isExclusionClassifying && (
                        <span className={styles['enable-all-spinner']} aria-hidden="true" />
                      )}
                      <span className={styles['enable-all-count']}>
                        {enabledCount} / {orderedSources.length}
                      </span>
                    </button>
                  )
                })()}
                {(() => {
                  const activePdfVerifying = Boolean(effectivePdfId && isPdfVerifying(effectivePdfId))
                  const activePdfStarting = Boolean(effectivePdfId && isPdfStarting(effectivePdfId))
                  const btnTitle = activePdfVerifying
                    ? t('verification.stopVerification')
                    : activePdfStarting
                      ? t('verification.startingVerification')
                      : t('verification.verifyNonValid')
                  return (
                    <button
                      className={`${styles['toolbar-btn']} ${styles['toolbar-btn-accent']} ${activePdfStarting ? styles['verify-btn-starting'] : ''}`}
                      onClick={() => effectivePdfId && handleVerifyOrCancelNonValidPdf(effectivePdfId)}
                      disabled={!effectivePdfId || ((isAnyVerifying || isAnyStarting || verifyAllActive) && !activePdfVerifying && !activePdfStarting)}
                      aria-busy={activePdfStarting || undefined}
                      title={btnTitle}
                      aria-label={btnTitle}
                    >
                      {activePdfVerifying ? (
                        <span aria-hidden="true">{'■'}</span>
                      ) : activePdfStarting ? (
                        <span className={styles['verify-btn-spinner']} aria-hidden="true" />
                      ) : (
                        <span aria-hidden="true">{'▶'}</span>
                      )}
                      <svg className={styles['non-valid-swatch']} width="9" height="9" viewBox="0 0 10 10" aria-hidden="true">
                        <polygon points="0,0 10,0 0,10" fill={DECISION_HEX.citationBorder} />
                        <polygon points="10,0 10,10 0,10" fill={DECISION_HEX.fabricatedBorder} />
                      </svg>
                    </button>
                  )
                })()}
              </div>
              <div className={styles['toolbar-center']}>
                <div className={styles['toolbar-search-wrap']}>
                  <button
                    type="button"
                    className={`${styles['search-turbo-btn']} ${strongMatchEnabled ? styles['search-turbo-btn-active'] : ''}`}
                    onClick={() => updateSetting('strong_match_enabled', !strongMatchEnabled)}
                    aria-pressed={strongMatchEnabled}
                    title={strongMatchEnabled ? t('verification.strongMatchDisable') : t('verification.strongMatchEnable')}
                    aria-label={strongMatchEnabled ? t('verification.strongMatchDisable') : t('verification.strongMatchEnable')}
                  >
                    <svg width="14" height="14" viewBox="0 0 24 24" fill={strongMatchEnabled ? 'currentColor' : 'none'} stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                      <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>
                    </svg>
                  </button>
                  <input
                    type="text"
                    className={styles['toolbar-search']}
                    value={cardSearchQuery}
                    onChange={(e) => setCardSearchQuery(e.target.value)}
                    placeholder={effectivePdfId ? t('verification.searchPlaceholderPdf', { name: (pdfs.find(p => p.id === effectivePdfId)?.name ?? '').replace(/\.[^.]+$/, '') }) : t('verification.searchPlaceholder')}
                    aria-label={effectivePdfId ? t('verification.searchPlaceholderPdf', { name: (pdfs.find(p => p.id === effectivePdfId)?.name ?? '').replace(/\.[^.]+$/, '') }) : t('verification.searchPlaceholder')}
                  />
                  <button
                    type="button"
                    className={styles['search-export-btn']}
                    onClick={handleExportVerificationReport}
                    disabled={!effectivePdfId || !currentSummary || exportingReport || isVerificationRunning || Boolean(effectivePdfId && isPdfStarting(effectivePdfId))}
                    title={(isVerificationRunning || Boolean(effectivePdfId && isPdfStarting(effectivePdfId))) ? t('verification.exportPdfRunning') : t('verification.exportPdf')}
                    aria-label={(isVerificationRunning || Boolean(effectivePdfId && isPdfStarting(effectivePdfId))) ? t('verification.exportPdfRunning') : t('verification.exportPdf')}
                  >
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/>
                      <polyline points="7 10 12 15 17 10"/>
                      <line x1="12" y1="15" x2="12" y2="3"/>
                    </svg>
                  </button>
                </div>
              </div>
              <div className={styles['toolbar-right']}>
                {(() => {
                  const filterLabel = !hasFilterableResults
                    ? t('verification.filterNeedsVerification')
                    : effectiveHideValid
                      ? t('verification.showAllCards')
                      : t('verification.hideValid')
                  return (
                    <button
                      type="button"
                      className={`${styles['toolbar-btn']} ${styles['toolbar-btn-export']} ${effectiveHideValid ? styles['toolbar-btn-filter-active'] : ''}`}
                      onClick={() => setHideValid(v => !v)}
                      disabled={!effectivePdfId || !hasFilterableResults}
                      aria-pressed={effectiveHideValid}
                      title={filterLabel}
                      aria-label={filterLabel}
                    >
                      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                        <polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/>
                      </svg>
                    </button>
                  )
                })()}
                <div
                  className={styles['sort-dropdown']}
                  ref={sortDropdownRef}
                >
                  <button
                    type="button"
                    className={`${styles['toolbar-btn']} ${styles['sort-active']}`}
                    title={t('verification.sort.label')}
                    aria-haspopup="menu"
                    aria-expanded={sortOpen}
                    onClick={() => setSortOpen(o => !o)}
                  >
                    {t(`verification.sort.${cardSortKey}`)}
                    <span className={styles['sort-arrow']}>{cardSortAsc ? '\u2191' : '\u2193'}</span>
                    <span className={styles['sort-caret']} aria-hidden="true">{'\u25be'}</span>
                  </button>
                  {sortOpen && (
                    <ul className={styles['sort-menu']} role="menu" data-webview-occluder="">
                      {(['ref', 'decision', 'status', 'enabled'] as const).map(key => (
                        <li key={key} role="none">
                          <button
                            type="button"
                            role="menuitem"
                            className={cardSortKey === key ? styles['sort-active'] : ''}
                            onClick={() => { toggleCardSort(key); setSortOpen(false) }}
                          >
                            <span>{t(`verification.sort.${key}`)}</span>
                            {cardSortKey === key && (
                              <span className={styles['sort-arrow']}>{cardSortAsc ? '\u2191' : '\u2193'}</span>
                            )}
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            </div>

            {/* Source cards (virtualized for large PDFs) */}
            <VirtualizedSourceList
              cards={displayedSourceCards}
              cardListRef={cardListRef}
              scrollToCardRef={scrollToCardRef}
              selectedSourceId={selectedSourceId}
              dropTargetIdx={dropTargetIdx}
              dragSourceId={dragSourceId}
              verifyTexts={verifyTexts}
              sourceOriginalTexts={sourceOriginalTexts}
              enabledDatabases={enabledDatabases}
              browserOverlayOpen={browserOverlayOpen}
              cardActions={cardActions}
              emptyState={(() => {
                const hasSearch = cardSearchQuery.trim().length > 0
                if (!hasSearch && !effectiveHideValid) return undefined
                return (
                  <div className={styles['card-list-empty']}>
                    <svg className={styles['card-list-empty-icon']} width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                      {effectiveHideValid ? (
                        <polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/>
                      ) : (
                        <>
                          <circle cx="11" cy="11" r="8"/>
                          <line x1="21" y1="21" x2="16.65" y2="16.65"/>
                        </>
                      )}
                    </svg>
                    <p className={styles['card-list-empty-title']}>
                      {hasSearch && effectiveHideValid
                        ? t('verification.emptyFilteredSearch')
                        : hasSearch
                          ? t('verification.emptySearch')
                          : t('verification.emptyNonValid')}
                    </p>
                    {!hasSearch && effectiveHideValid && (
                      <p className={styles['card-list-empty-sub']}>
                        {t('verification.emptyNonValidSub')}
                      </p>
                    )}
                    <div className={styles['card-list-empty-actions']}>
                      {hasSearch && (
                        <button
                          type="button"
                          className={styles['toolbar-btn']}
                          onClick={() => setCardSearchQuery('')}
                        >
                          {t('verification.clearSearch')}
                        </button>
                      )}
                      {effectiveHideValid && (
                        <button
                          type="button"
                          className={styles['toolbar-btn']}
                          onClick={() => setHideValid(false)}
                        >
                          {t('verification.showAllCards')}
                        </button>
                      )}
                    </div>
                  </div>
                )
              })()}
            />
          </>
        )}

        {/* Scholar scan compact progress bar — mounted outside the active-PDF
            branch so CAPTCHA Resume/Cancel controls and cross-PDF [ref] jumps
            stay reachable while API verification moves to another PDF. */}
        <ScholarScanBanner
          allPdfs={allPdfs}
          sourcesByPdf={sourcesByPdf}
          effectivePdfId={effectivePdfId}
          onSelectPdf={selectPdf}
          onJumpToSource={jumpToSource}
          onResumeCaptcha={handleResumeClick}
          onFocusCaptcha={() => {
            if (browserOverlayOpen) {
              maximizeOverlay()
            } else if (scholarCaptchaUrl) {
              openOverlayWithUrl(scholarCaptchaUrl)
            }
          }}
        />

        {browserOverlayOpen && (
          <ScholarOverlayPanel
            scholarStatus={scholarStatus}
            browserOverlayHeight={browserOverlayHeight}
            browserOverlayRef={browserOverlayRef}
            browserWebviewRef={browserWebviewRef}
            browserOverlayUrl={browserOverlayUrl}
            browserCurrentUrl={browserCurrentUrl}
            browserCanGoBack={browserCanGoBack}
            browserCanGoForward={browserCanGoForward}
            isOverlayCollapsed={isOverlayCollapsed}
            browserZoomFactor={browserZoomFactor}
            overlayResizing={overlayResizing}
            findBarOpen={findBarOpen}
            findInputRef={findInputRef}
            findQuery={findQuery}
            findActive={findActive}
            findTotal={findTotal}
            onStartOverlayResize={startOverlayResize}
            onEndOverlayResize={() => {
              setOverlayResizing(false)
              overlayResizeStartRef.current = null
            }}
            onGoBack={goBrowserBack}
            onGoForward={goBrowserForward}
            onReload={reloadBrowserView}
            onMaximize={maximizeOverlay}
            onZoomOut={zoomBrowserOut}
            onResetZoom={resetBrowserZoom}
            onZoomIn={zoomBrowserIn}
            onToggleFindBar={() => findBarOpen ? closeFindBar() : openFindBar()}
            onOpenExternal={openExternal}
            onClose={closeBrowserOverlay}
            onFindQueryChange={(next) => {
              setFindQuery(next)
              runFindInPage(next, { findNext: false })
            }}
            onNavigateFind={navigateFind}
            onCloseFindBar={closeFindBar}
          />
        )}
        {/* Hidden webview for the Scholar scanner. Mounted unconditionally
            (sibling of the empty-state branches above) so switching PDFs
            doesn't recreate the native guest while sources are being
            lazy-loaded into the store. `background` tells the host to keep it
            alive off-screen at 1280×800 regardless of tab visibility. */}
        <atfi-webview
          ref={scholarScanWebviewRef}
          src="about:blank"
          partition="persist:scholar-panel"
          background=""
          style={{ position: 'fixed', left: '-9999px', top: '0', width: '1280px', height: '800px', opacity: 0, pointerEvents: 'none' } as React.CSSProperties}
        />
      </section>

      {/* Right Panel: Source Detail */}
      <VerificationDetailPanel
        selectedSourceId={selectedSourceId}
        currentSource={currentSource}
        currentResult={currentResult}
        selectedProgress={selectedProgress}
        selectedTitleOrText={selectedTitleOrText}
        selectedParsedTitle={selectedParsedTitle}
        verifyTextForSelected={selectedSourceId ? verifyTexts[selectedSourceId] : undefined}
        enabledDatabases={enabledDatabases}
        selectedMatchDb={selectedMatchDb}
        matchExpanded={matchExpanded}
        browserOverlayOpen={browserOverlayOpen}
        isStartingSource={Boolean(selectedSourceId && startingReverifySourceIds.has(selectedSourceId))}
        buildDbSearchUrl={buildDbSearchUrl}
        onCloseOverlay={closeBrowserOverlay}
        onScrollToSelectedCard={() => {
          if (selectedSourceId) scrollCardIntoView(selectedSourceId, 'smooth')
        }}
        onReverifyOrCancelSource={handleReverifyOrCancelSource}
        onOverrideStatus={handleOverride}
        onSetDecisionTag={(decision) => {
          if (!effectivePdfId || !selectedSourceId) return
          pendingScrollCardIdRef.current = selectedSourceId
          useVerificationStore.getState().setDecisionTag(effectivePdfId, selectedSourceId, decision)
        }}
        onOpenScholarOverlay={openScholarOverlay}
        onOpenGoogleOverlay={openGoogleOverlay}
        onSelectMatchDb={(db) => {
          setSelectedMatchDb(db)
          setMatchExpanded(false)
        }}
        onToggleMatchExpanded={() => setMatchExpanded(v => !v)}
        onOpenOverlayWithUrl={openOverlayWithUrl}
      />
    </div>
  )
}
