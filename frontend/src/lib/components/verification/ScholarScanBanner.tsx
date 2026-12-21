import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import type { DecisionTag, PdfDocument, SourceRectangle } from '../../api/types'
import { useScholarScanStore } from '../../stores/scholar-scan-store'
import { useVerificationStore } from '../../stores/verification-store'
import { shouldAutoScholarScan } from '../../verification/tagState'
import styles from './VerificationPage.module.css'

interface ScholarScanBannerProps {
  allPdfs: PdfDocument[]
  sourcesByPdf: Record<string, SourceRectangle[]>
  effectivePdfId: string | null
  onSelectPdf: (pdfId: string) => void
  onJumpToSource: (pdfId: string, sourceId: string) => void
  onResumeCaptcha: () => void
  onFocusCaptcha?: () => void
}

function decisionLabel(t: (key: string) => string, decision: DecisionTag): string {
  if (decision === 'valid') return t('verification.validTag')
  if (decision === 'citation') return t('verification.citationTag')
  return t('verification.fabricatedTag')
}

function decisionPillClass(decision: DecisionTag): string {
  if (decision === 'valid') return styles['scholar-pill-valid']
  if (decision === 'citation') return styles['scholar-pill-citation']
  return styles['scholar-pill-fabricated']
}

export function ScholarScanBanner({
  allPdfs,
  sourcesByPdf,
  effectivePdfId,
  onSelectPdf,
  onJumpToSource,
  onResumeCaptcha,
  onFocusCaptcha,
}: ScholarScanBannerProps) {
  const { t } = useTranslation()
  const status = useScholarScanStore(s => s.status)
  const phase = useScholarScanStore(s => s.phase)
  const queue = useScholarScanStore(s => s.queue)
  const pendingScans = useScholarScanStore(s => s.pendingScans)
  const activePdfId = useScholarScanStore(s => s.activePdfId)
  const activeSourceId = useScholarScanStore(s => s.activeSourceId)
  const currentIndex = useScholarScanStore(s => s.currentIndex)
  const totalInQueue = useScholarScanStore(s => s.totalInQueue)
  const resultCounts = useScholarScanStore(s => s.resultCounts)
  const recentResults = useScholarScanStore(s => s.recentResults)
  const removePendingScan = useScholarScanStore(s => s.removePendingScan)
  const clearPendingScans = useScholarScanStore(s => s.clearPendingScans)
  const skipCurrentScan = useScholarScanStore(s => s.skipCurrentScan)
  const cancelScan = useScholarScanStore(s => s.cancelScan)

  const [popoverOpen, setPopoverOpen] = useState(false)
  const [popoverOpensDown, setPopoverOpensDown] = useState(false)
  const bannerWrapRef = useRef<HTMLDivElement | null>(null)

  const togglePopover = () => {
    setPopoverOpen(prev => {
      const next = !prev
      if (next && bannerWrapRef.current) {
        const bannerTop = bannerWrapRef.current.getBoundingClientRect().top
        const containerTop = bannerWrapRef.current.parentElement?.getBoundingClientRect().top ?? 0
        setPopoverOpensDown(bannerTop - containerTop < 260)
      }
      return next
    })
  }

  const isVisible = status === 'scanning' || status === 'captcha'
  const isCaptcha = status === 'captcha'

  // Close popover if the scan ends or when clicking outside / pressing Escape.
  useEffect(() => {
    if (!isVisible) setPopoverOpen(false)
  }, [isVisible])

  useEffect(() => {
    if (!popoverOpen) return
    const onDocMouseDown = (e: MouseEvent) => {
      if (bannerWrapRef.current && !bannerWrapRef.current.contains(e.target as Node)) {
        setPopoverOpen(false)
      }
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setPopoverOpen(false)
    }
    document.addEventListener('mousedown', onDocMouseDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onDocMouseDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [popoverOpen])

  const pdfNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const p of allPdfs) map.set(p.id, p.name)
    return map
  }, [allPdfs])

  const lookupSource = (pdfId: string | null | undefined, sourceId: string | null | undefined) => {
    if (!pdfId || !sourceId) return undefined
    return (sourcesByPdf[pdfId] ?? []).find(s => s.id === sourceId)
  }

  // Active item currently being processed (or next up)
  const clampedIdx = Math.min(currentIndex, Math.max(0, queue.length - 1))
  const currentItem = queue[clampedIdx]
  const resolvedPdfId = activePdfId ?? currentItem?.pdfId ?? null
  const resolvedPdfName = resolvedPdfId ? (pdfNameById.get(resolvedPdfId) ?? null) : null
  const isOtherPdfActive = Boolean(resolvedPdfId && effectivePdfId && resolvedPdfId !== effectivePdfId)

  const phaseSourceId = activeSourceId ?? currentItem?.sourceId ?? null
  const phaseSource = lookupSource(resolvedPdfId, phaseSourceId)
  const phaseRefLabel = phaseSource?.ref_number != null ? `[${phaseSource.ref_number}]` : null

  const lastResult = recentResults[0] ?? null
  const lastSource = lastResult ? lookupSource(lastResult.pdfId, lastResult.sourceId) : undefined
  const lastRefLabel = lastSource?.ref_number != null ? `[${lastSource.ref_number}]` : '[?]'

  const progressPct = totalInQueue > 0 ? Math.min(100, Math.round((currentIndex / totalInQueue) * 100)) : 0
  const isIndeterminate = !isCaptcha && (phase === 'preparing' || totalInQueue === 0)
  const isWaitingPhase = !isCaptcha && (phase === 'pacing' || phase === 'cooldown')

  const phaseText = (() => {
    if (isCaptcha) return t('verification.scholarPhase.captcha')
    if (phase === 'preparing' || totalInQueue === 0) return t('verification.scholarPreparing')
    if (phase === 'loading') return t('verification.scholarPhase.searching')
    if (phase === 'fetching_apa') return t('verification.scholarPhase.fetchingApa')
    if (phase === 'scoring') return t('verification.scholarPhase.scoring')
    if (phase === 'cooldown') return t('verification.scholarPhase.cooldown')
    if (phase === 'pacing') return t('verification.scholarPhase.pacing')
    return t('verification.scholarPhase.searching')
  })()

  // Compute compact estimate for each pending scan only when popover is open.
  const pendingSummaries = useMemo(() => {
    if (!popoverOpen && pendingScans.length === 0) return []
    const resultsByPdf = useVerificationStore.getState().resultsByPdf
    return pendingScans.map((scan) => {
      const pdfName = pdfNameById.get(scan.pdfId) ?? 'PDF'
      const isSingleSource = Boolean(scan.sourceIds && scan.sourceIds.length > 0)
      if (isSingleSource && scan.sourceIds) {
        const firstSrc = (sourcesByPdf[scan.pdfId] ?? []).find(s => s.id === scan.sourceIds![0])
        return {
          ...scan,
          pdfName,
          isSingleSource: true,
          firstSourceId: scan.sourceIds[0],
          refLabel: firstSrc?.ref_number != null ? `[${firstSrc.ref_number}]` : null,
          sourceCount: scan.sourceIds.length,
        }
      }
      const pdfResults = resultsByPdf[scan.pdfId] ?? {}
      const pdfSources = sourcesByPdf[scan.pdfId] ?? []
      const estCount = pdfSources.filter(s => shouldAutoScholarScan(pdfResults[s.id])).length
      return {
        ...scan,
        pdfName,
        isSingleSource: false,
        firstSourceId: null as string | null,
        refLabel: null as string | null,
        sourceCount: estCount,
      }
    })
  }, [pendingScans, pdfNameById, sourcesByPdf, popoverOpen])

  if (!isVisible) return null

  const totalTally = resultCounts.valid + resultCounts.citation + resultCounts.fabricated
  const hasPopoverContent = pendingScans.length > 0 || recentResults.length > 0

  const lastResultTooltip = lastResult
    ? (() => {
        const currentLabel = decisionLabel(t, lastResult.decision)
        const prevLabel = lastResult.previousDecision
          ? decisionLabel(t, lastResult.previousDecision)
          : null
        const transition = prevLabel && prevLabel !== currentLabel
          ? `${prevLabel} → ${currentLabel}`
          : currentLabel
        const detail = lastResult.fromCache
          ? t('verification.scholarCachedShort')
          : lastResult.candidatesCount > 0
            ? t('verification.scholarGotResults')
            : t('verification.scholarNoResults')
        return `${lastRefLabel} · ${transition} (${detail}) — ${t('verification.scholarJumpToSource')}`
      })()
    : ''

  return (
    <div
      ref={bannerWrapRef}
      className={`${styles['scholar-scan-bar']} ${isCaptcha ? styles['scholar-scan-bar-captcha'] : ''}`}
      role="status"
      aria-live="polite"
    >
      {/* Integrated thin top progress bar */}
      <div className={styles['scholar-progress-track']} aria-hidden="true">
        <div
          className={[
            styles['scholar-progress-fill'],
            isIndeterminate ? styles['scholar-progress-indeterminate'] : '',
            isCaptcha ? styles['scholar-progress-captcha'] : '',
            isWaitingPhase ? styles['scholar-progress-pacing'] : '',
          ].filter(Boolean).join(' ')}
          style={isIndeterminate ? undefined : { width: `${progressPct}%` }}
        />
      </div>

      {/* Expandable queue & recent-results popover (opens upward normally, flips downward when banner sits high above a tall CAPTCHA overlay) */}
      {popoverOpen && hasPopoverContent && (
        <div
          className={`${styles['scholar-popover']} ${popoverOpensDown ? styles['scholar-popover-down'] : ''}`}
          data-webview-occluder=""
        >
          {recentResults.length > 0 && (
            <div className={styles['scholar-popover-section']}>
              <div className={styles['scholar-popover-header']}>
                <span className={styles['scholar-popover-title']}>
                  {t('verification.scholarRecentResults')}
                  {resolvedPdfName ? ` · ${resolvedPdfName}` : ''}
                </span>
                <span className={styles['scholar-popover-meta']}>
                  {currentIndex}/{totalInQueue}
                </span>
              </div>
              <div className={styles['scholar-popover-list']}>
                {recentResults.map((entry, idx) => {
                  const src = lookupSource(entry.pdfId, entry.sourceId)
                  const refText = src?.ref_number != null ? `[${src.ref_number}]` : '[?]'
                  const pdfLabel = pdfNameById.get(entry.pdfId)
                  const showPdfTag = entry.pdfId !== resolvedPdfId && pdfLabel
                  const decLabel = decisionLabel(t, entry.decision)
                  const prevLabel = entry.previousDecision
                    ? decisionLabel(t, entry.previousDecision)
                    : null
                  return (
                    <button
                      key={`${entry.pdfId}-${entry.sourceId}-${idx}`}
                      type="button"
                      className={styles['scholar-popover-row']}
                      onClick={() => {
                        onJumpToSource(entry.pdfId, entry.sourceId)
                        setPopoverOpen(false)
                      }}
                      title={t('verification.scholarJumpToSource')}
                    >
                      <span className={styles['scholar-popover-ref']}>{refText}</span>
                      {showPdfTag && (
                        <span className={styles['scholar-popover-pdf-tag']}>{pdfLabel}</span>
                      )}
                      <span className={styles['scholar-popover-transition']}>
                        {entry.upgraded && prevLabel ? (
                          <>
                            <span className={styles['scholar-popover-prev']}>{prevLabel}</span>
                            <span className={styles['scholar-popover-arrow']}>→</span>
                          </>
                        ) : entry.candidatesCount === 0 ? (
                          <span className={styles['scholar-popover-muted']}>
                            {t('verification.scholarNoResults')}
                          </span>
                        ) : entry.fromCache ? (
                          <span className={styles['scholar-popover-muted']}>
                            {t('verification.scholarCachedShort')}
                          </span>
                        ) : null}
                      </span>
                      <span className={`${styles['scholar-decision-pill']} ${decisionPillClass(entry.decision)}`}>
                        {entry.upgraded ? '↑ ' : ''}{decLabel}
                      </span>
                    </button>
                  )
                })}
              </div>
            </div>
          )}

          {pendingSummaries.length > 0 && (
            <div className={styles['scholar-popover-section']}>
              <div className={styles['scholar-popover-header']}>
                <span className={styles['scholar-popover-title']}>
                  {t('verification.scholarQueuedTitle', { count: pendingSummaries.length })}
                </span>
                <button
                  type="button"
                  className={styles['scholar-popover-clear']}
                  onClick={clearPendingScans}
                >
                  {t('verification.scholarClearQueue')}
                </button>
              </div>
              <div className={styles['scholar-popover-list']}>
                {pendingSummaries.map((item) => (
                  <div key={item.id} className={styles['scholar-popover-queue-row']}>
                    <button
                      type="button"
                      className={styles['scholar-popover-queue-main']}
                      onClick={() => {
                        if (item.isSingleSource && item.firstSourceId) {
                          onJumpToSource(item.pdfId, item.firstSourceId)
                        } else {
                          onSelectPdf(item.pdfId)
                        }
                        setPopoverOpen(false)
                      }}
                      title={item.pdfName}
                    >
                      {item.isSingleSource && item.refLabel && (
                        <span className={styles['scholar-popover-ref']}>{item.refLabel}</span>
                      )}
                      <span className={styles['scholar-popover-queue-name']}>{item.pdfName}</span>
                      {!item.isSingleSource && item.sourceCount > 0 && (
                        <span className={styles['scholar-popover-queue-count']}>
                          {t('verification.scholarQueuedSources', { count: item.sourceCount })}
                        </span>
                      )}
                    </button>
                    <button
                      type="button"
                      className={styles['scholar-popover-remove']}
                      onClick={() => removePendingScan(item.id)}
                      title={t('verification.scholarRemoveQueued')}
                      aria-label={t('verification.scholarRemoveQueued')}
                    >
                      ×
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {/* Compact single-row banner */}
      <div className={styles['scholar-bar-left']}>
        <span
          className={[
            styles['scholar-status-indicator'],
            isCaptcha
              ? styles['scholar-status-captcha']
              : isWaitingPhase
                ? styles['scholar-status-pacing']
                : styles['scholar-status-active'],
          ].filter(Boolean).join(' ')}
          aria-hidden="true"
        />
        <span className={styles['scholar-brand-label']}>
          {t('verification.scholarScanShort')}
        </span>

        {resolvedPdfId && resolvedPdfName && (
          <button
            type="button"
            className={`${styles['scholar-pdf-chip']} ${isOtherPdfActive ? styles['scholar-pdf-chip-other'] : ''}`}
            onClick={() => onSelectPdf(resolvedPdfId)}
            title={
              isOtherPdfActive
                ? `${resolvedPdfName} — ${t('verification.scholarSwitchToPdf')}`
                : resolvedPdfName
            }
          >
            {resolvedPdfName}
          </button>
        )}

        {totalInQueue > 0 && (
          <span className={styles['scholar-count-pill']}>
            {currentIndex}/{totalInQueue}
          </span>
        )}
      </div>

      {/* Live phase / info text */}
      <div className={styles['scholar-bar-phase']}>
        {isCaptcha && onFocusCaptcha ? (
          <button
            type="button"
            className={styles['scholar-captcha-link']}
            onClick={onFocusCaptcha}
          >
            {phaseText}
          </button>
        ) : (
          <span className={`${styles['scholar-phase-text']} ${isWaitingPhase ? styles['scholar-phase-muted'] : ''}`}>
            {phaseText}
          </span>
        )}

        {!isCaptcha && phase !== 'preparing' && resolvedPdfId && phaseSourceId && phaseRefLabel && (
          <button
            type="button"
            className={styles['scholar-ref-btn']}
            onClick={() => onJumpToSource(resolvedPdfId, phaseSourceId)}
            title={t('verification.scholarJumpToSource')}
          >
            {phaseRefLabel}
          </button>
        )}
      </div>

      {/* Last scanned result with clickable [ref] + decision badge */}
      {lastResult && (
        <div className={styles['scholar-last-result']} title={lastResultTooltip}>
          <button
            type="button"
            className={styles['scholar-ref-btn']}
            onClick={() => onJumpToSource(lastResult.pdfId, lastResult.sourceId)}
            title={lastResultTooltip}
          >
            {lastRefLabel}
          </button>
          <button
            type="button"
            className={`${styles['scholar-decision-pill']} ${decisionPillClass(lastResult.decision)} ${lastResult.upgraded ? styles['scholar-pill-upgraded'] : ''}`}
            onClick={() => onJumpToSource(lastResult.pdfId, lastResult.sourceId)}
            title={lastResultTooltip}
          >
            {lastResult.upgraded ? '↑ ' : ''}
            {decisionLabel(t, lastResult.decision)}
          </button>
        </div>
      )}

      {/* Compact running tally dots */}
      {totalTally > 0 && (
        <div
          className={styles['scholar-tally']}
          title={`${t('verification.validTag')}: ${resultCounts.valid} · ${t('verification.citationTag')}: ${resultCounts.citation} · ${t('verification.fabricatedTag')}: ${resultCounts.fabricated}`}
        >
          {resultCounts.valid > 0 && (
            <span className={styles['scholar-tally-item']}>
              <span className={`${styles['scholar-tally-dot']} ${styles['scholar-dot-valid']}`} />
              {resultCounts.valid}
            </span>
          )}
          {resultCounts.citation > 0 && (
            <span className={styles['scholar-tally-item']}>
              <span className={`${styles['scholar-tally-dot']} ${styles['scholar-dot-citation']}`} />
              {resultCounts.citation}
            </span>
          )}
          {resultCounts.fabricated > 0 && (
            <span className={styles['scholar-tally-item']}>
              <span className={`${styles['scholar-tally-dot']} ${styles['scholar-dot-fabricated']}`} />
              {resultCounts.fabricated}
            </span>
          )}
        </div>
      )}

      {/* Right actions: Queue toggle, Resume (CAPTCHA), Skip, Cancel */}
      <div className={styles['scholar-bar-actions']}>
        {hasPopoverContent && (
          <button
            type="button"
            className={`${styles['scholar-queue-btn']} ${pendingScans.length > 0 ? styles['scholar-queue-btn-accent'] : ''} ${popoverOpen ? styles['scholar-queue-btn-open'] : ''}`}
            onClick={togglePopover}
            aria-expanded={popoverOpen}
            title={
              pendingScans.length > 0
                ? t('verification.scholarQueuedTooltip', { count: pendingScans.length })
                : t('verification.scholarRecentResults')
            }
          >
            {pendingScans.length > 0
              ? t('verification.scholarQueuedBadge', { count: pendingScans.length })
              : t('verification.scholarLogBadge', { count: recentResults.length })}
            <span className={styles['scholar-queue-caret']} aria-hidden="true">
              {popoverOpen ? '▾' : '▴'}
            </span>
          </button>
        )}

        {isCaptcha && (
          <button
            type="button"
            className={`${styles['action-btn']} ${styles['scholar-btn-resume']}`}
            onClick={onResumeCaptcha}
          >
            {t('verification.scholarResume')}
          </button>
        )}

        {pendingScans.length > 0 && (
          <button
            type="button"
            className={`${styles['action-btn']} ${styles['scholar-btn-compact']}`}
            onClick={skipCurrentScan}
            title={t('verification.scholarSkipCurrentTooltip')}
          >
            {t('verification.scholarSkip')}
          </button>
        )}

        <button
          type="button"
          className={`${styles['action-btn']} ${styles['scholar-btn-compact']}`}
          onClick={cancelScan}
          title={
            pendingScans.length > 0
              ? t('verification.scholarCancelAllTooltip')
              : t('verification.scholarCancel')
          }
        >
          {t('verification.scholarCancel')}
        </button>
      </div>
    </div>
  )
}
