import type React from 'react'
import { useEffect, useRef } from 'react'
import { useTranslation } from 'react-i18next'
import type { DbCheckEntry, DecisionTag, MatchResult, SourceRectangle, VerificationResult } from '../../api/types'
import { STATUS_HEX } from '../../constants/colors'
import { dbScoreColor, dbScoreIcon } from '../../utils/status-helpers'
import { computeCarouselWheelStep, type CarouselWheelState } from '../../verification/matchCarouselWheel'
import { effectiveDecisionTag } from '../../verification/tagState'
import styles from './VerificationPage.module.css'

interface MatchCardCarouselProps {
  sourceId: string
  allResults: MatchResult[]
  selectedMatchDb: string | null
  matchExpanded: boolean
  onSelectMatchDb: (db: string) => void
  onToggleMatchExpanded: () => void
  onOpenOverlayWithUrl: (url: string) => void
}

function MatchCardCarousel({
  sourceId,
  allResults,
  selectedMatchDb,
  matchExpanded,
  onSelectMatchDb,
  onToggleMatchExpanded,
  onOpenOverlayWithUrl,
}: MatchCardCarouselProps) {
  const { t } = useTranslation()
  const carouselRef = useRef<HTMLDivElement>(null)
  const wheelStateRef = useRef<CarouselWheelState>({ accum: 0, lastTs: 0 })

  const bestDb = allResults[0].database
  const activeDb = selectedMatchDb ?? bestDb
  const foundIndex = allResults.findIndex(m => m.database === activeDb)
  const activeIndex = foundIndex >= 0 ? foundIndex : 0
  const bm = allResults[activeIndex]
  const bmAuthors = bm.authors ?? []
  const isBestVisible = bm.database === bestDb

  const prevRef = useRef({ sourceId, index: activeIndex })
  let slideDir: 'next' | 'prev' | null = null
  if (prevRef.current.sourceId === sourceId && prevRef.current.index !== activeIndex) {
    slideDir = activeIndex > prevRef.current.index ? 'next' : 'prev'
  }
  useEffect(() => {
    prevRef.current = { sourceId, index: activeIndex }
  }, [sourceId, activeIndex])

  useEffect(() => {
    wheelStateRef.current = { accum: 0, lastTs: 0 }
  }, [sourceId])

  useEffect(() => {
    const el = carouselRef.current
    if (!el || allResults.length <= 1) return
    const handleWheel = (e: WheelEvent) => {
      const { nextIndex, preventDefault, nextState } = computeCarouselWheelStep(
        wheelStateRef.current,
        {
          deltaX: e.deltaX,
          deltaY: e.deltaY,
          deltaMode: e.deltaMode,
          ctrlKey: e.ctrlKey,
          now: Date.now(),
        },
        activeIndex,
        allResults.length,
      )
      wheelStateRef.current = nextState
      if (preventDefault) e.preventDefault()
      if (nextIndex !== activeIndex) {
        onSelectMatchDb(allResults[nextIndex].database)
      }
    }
    el.addEventListener('wheel', handleWheel, { passive: false })
    return () => el.removeEventListener('wheel', handleWheel)
  }, [allResults, activeIndex, onSelectMatchDb])

  const extras: { key: string; label: string; value: string }[] = []
  if (bm.volume) extras.push({ key: 'volume', label: t('verification.volume'), value: bm.volume })
  if (bm.issue) extras.push({ key: 'issue', label: t('verification.issue'), value: bm.issue })
  if (bm.pages) extras.push({ key: 'pages', label: t('verification.pages'), value: bm.pages })
  if (bm.publisher) extras.push({ key: 'publisher', label: t('verification.publisher'), value: bm.publisher })
  if (bm.editor && bm.editor.length > 0) extras.push({ key: 'editor', label: t('verification.editor'), value: bm.editor.join(', ') })
  if (bm.document_type) extras.push({ key: 'documentType', label: t('verification.documentType'), value: bm.document_type })
  if (bm.language) extras.push({ key: 'language', label: t('verification.language'), value: bm.language })
  if (bm.issn && bm.issn.length > 0) extras.push({ key: 'issn', label: t('verification.issn'), value: bm.issn.join(', ') })
  if (bm.isbn && bm.isbn.length > 0) extras.push({ key: 'isbn', label: t('verification.isbn'), value: bm.isbn.join(', ') })
  const hasExtras = extras.length > 0

  const slideClass =
    slideDir === 'next'
      ? styles['match-card-slide-next']
      : slideDir === 'prev'
        ? styles['match-card-slide-prev']
        : ''

  return (
    <div ref={carouselRef} className={styles['match-card-carousel']}>
      {allResults.length > 1 && (
        <div className={styles['match-card-dots']} role="tablist">
          {allResults.map(m => {
            const isActive = m.database === bm.database
            const isBest = m.database === bestDb
            const dotStyle = { '--dot-color': dbScoreColor(m.score) } as React.CSSProperties
            return (
              <button
                key={m.database}
                type="button"
                role="tab"
                aria-selected={isActive}
                title={t('verification.selectDbResult', { db: m.database })}
                className={`${styles['match-card-dot']} ${isActive ? styles['match-card-dot-active'] : ''} ${isBest ? styles['match-card-dot-best'] : ''}`}
                style={dotStyle}
                onClick={() => onSelectMatchDb(m.database)}
              />
            )
          })}
        </div>
      )}
      <div
        key={`${sourceId}:${bm.database}`}
        className={`${styles['match-card']} ${isBestVisible ? styles['match-card-with-ribbon'] : ''} ${slideClass}`}
      >
        {isBestVisible && (
          <span className={styles['match-card-ribbon']} aria-label={t('verification.bestRibbon')}>
            {t('verification.bestRibbon')}
          </span>
        )}
        <div className={styles['match-title']}>{bm.title}</div>
        {bmAuthors.length > 0 && (
          <div className={styles['match-meta']}>{bmAuthors.join(', ')}</div>
        )}
        {bm.journal && (
          <div className={styles['match-source']}>{bm.journal}</div>
        )}
        <div className={styles['match-meta-row']}>
          {bm.year && <span>{bm.year}</span>}
          {bm.doi && <span className={styles['match-doi']}>DOI: {bm.doi}</span>}
        </div>
        <div className={`${styles['match-meta-row']} ${styles['match-meta-row-actions']}`}>
          {bm.url ? (
            <button
              type="button"
              data-keeps-overlay=""
              className={styles['match-pill']}
              onClick={() => onOpenOverlayWithUrl(bm.url)}
              title={bm.url}
            >
              <span className={styles['match-db']}>{bm.database}</span>
              <span className={styles['match-score']} style={{ color: dbScoreColor(bm.score) }}>
                {Math.round(bm.score * 100)}%
              </span>
              <span className={styles['match-pill-arrow']}>&#x2197;</span>
            </button>
          ) : (
            <>
              <span className={styles['match-db']}>{bm.database}</span>
              <span className={styles['match-score']} style={{ color: dbScoreColor(bm.score) }}>
                {Math.round(bm.score * 100)}%
              </span>
            </>
          )}
          {hasExtras && (
            <button
              type="button"
              className={styles['match-toggle']}
              onClick={onToggleMatchExpanded}
              aria-expanded={matchExpanded}
            >
              {matchExpanded ? `${t('verification.lessDetails')} ▾` : `${t('verification.moreDetails')} ◂`}
            </button>
          )}
        </div>
        {hasExtras && matchExpanded && (
          <div className={styles['match-extras']}>
            {extras.map(ex => (
              <div key={ex.key} className={styles['match-extra-row']}>
                <span className={styles['match-extra-label']}>{ex.label}:</span>
                <span className={styles['match-extra-value']}>{ex.value}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}

interface VerificationDetailPanelProps {
  selectedSourceId: string | null
  currentSource: SourceRectangle | undefined
  currentResult: VerificationResult | undefined
  selectedProgress: { currentDb: string | null; checkedDbs: DbCheckEntry[] } | undefined
  selectedTitleOrText: string
  selectedParsedTitle: string | undefined
  verifyTextForSelected: string | undefined
  enabledDatabases: string[]
  selectedMatchDb: string | null
  matchExpanded: boolean
  browserOverlayOpen: boolean
  isStartingSource?: boolean
  buildDbSearchUrl: (db: string, query: string) => string
  onCloseOverlay: () => void
  onScrollToSelectedCard: () => void
  onReverifyOrCancelSource: () => void
  onOverrideStatus: (next: 'high' | 'medium' | 'low') => void
  onSetDecisionTag: (decision: DecisionTag) => void
  onOpenScholarOverlay: () => void
  onOpenGoogleOverlay: () => void
  onSelectMatchDb: (db: string) => void
  onToggleMatchExpanded: () => void
  onOpenOverlayWithUrl: (url: string) => void
}

export function VerificationDetailPanel({
  selectedSourceId,
  currentSource,
  currentResult,
  selectedProgress,
  selectedTitleOrText,
  selectedParsedTitle,
  verifyTextForSelected,
  enabledDatabases,
  selectedMatchDb,
  matchExpanded,
  browserOverlayOpen,
  isStartingSource = false,
  buildDbSearchUrl,
  onCloseOverlay,
  onScrollToSelectedCard,
  onReverifyOrCancelSource,
  onOverrideStatus,
  onSetDecisionTag,
  onOpenScholarOverlay,
  onOpenGoogleOverlay,
  onSelectMatchDb,
  onToggleMatchExpanded,
  onOpenOverlayWithUrl,
}: VerificationDetailPanelProps) {
  const { t } = useTranslation()

  return (
    <aside
      className={styles['verify-right']}
      onMouseDownCapture={(e) => {
        if (!browserOverlayOpen) return
        if ((e.target as HTMLElement | null)?.closest('[data-keeps-overlay]')) return
        onCloseOverlay()
      }}
    >
      {selectedSourceId && (
        <div className={styles['detail-top-row']}>
          <button
            className={styles['detail-ref-badge']}
            onClick={onScrollToSelectedCard}
            title={t('verification.scrollToCard')}
          >[{currentSource?.ref_number ?? '?'}]</button>
          <div className={styles['detail-top-center']}>
            {(() => {
              const isVerifying = currentResult?.status === 'in_progress'
              const isStarting = !isVerifying && isStartingSource
              return (
                <button
                  className={`${styles['action-btn']} ${styles['action-btn-accent']} ${isStarting ? styles['verify-btn-starting'] : ''}`}
                  onClick={onReverifyOrCancelSource}
                  aria-busy={isStarting || undefined}
                  title={
                    isVerifying
                      ? t('verification.stopVerification')
                      : isStarting
                        ? t('verification.startingVerification')
                        : t('verification.verifyThisSource')
                  }
                >
                  {isVerifying ? (
                    <><span>&#x25A0;</span> {t('verification.stop')}</>
                  ) : isStarting ? (
                    <><span className={styles['verify-btn-spinner']} aria-hidden="true" /> {t('verification.verify')}</>
                  ) : (
                    <><span>&#x21BB;</span> {t('verification.verify')}</>
                  )}
                </button>
              )
            })()}
          </div>
          <div className={styles['detail-top-match']}>
            {(() => {
              const status = currentResult?.status
              const isMarked = status === 'high' || status === 'medium' || status === 'low'
              const shown = isMarked ? status : 'high'
              const next: 'high' | 'medium' | 'low' = status === 'high' ? 'medium' : status === 'medium' ? 'low' : 'high'
              const symbol = shown === 'high' ? '✓' : shown === 'medium' ? '~' : 'X'
              const nextTitle = next === 'high'
                ? t('verification.markAsHigh')
                : next === 'medium'
                  ? t('verification.markAsMedium')
                  : t('verification.markAsLow')
              return (
                <button
                  className={`${styles['override-btn']} ${styles[`override-${shown}`]} ${isMarked ? styles[`override-${shown}-active`] : ''}`}
                  disabled={!currentResult || status === 'in_progress'}
                  onClick={() => onOverrideStatus(next)}
                  title={nextTitle}
                  aria-label={nextTitle}
                >{symbol}</button>
              )
            })()}
          </div>
        </div>
      )}
      <div className={styles['detail-body']}>
        {selectedSourceId ? (() => {
          const r = currentResult
          const hasCompletedResult = Boolean(r && r.status !== 'in_progress')
          return (
            <>
              <div className={styles['detail-action-row']}>
                {currentResult && (() => {
                  const decision = effectiveDecisionTag(currentResult)
                  const DECISIONS = [
                    { key: 'valid', cls: styles['valid-tag'], label: t('verification.validTag'), tip: t('verification.validTagTooltip') },
                    { key: 'citation', cls: styles['citation-tag'], label: t('verification.citationTag'), tip: t('verification.citationTagTooltip') },
                    { key: 'fabricated', cls: styles['fabricated-tag'], label: t('verification.fabricatedTag'), tip: t('verification.fabricatedTagTooltip') },
                  ] as const
                  return DECISIONS.map(d => (
                    <button
                      key={d.key}
                      type="button"
                      className={`${d.cls} ${styles['detail-decision-pill']} ${decision !== d.key ? styles['detail-decision-inactive'] : ''}`}
                      title={d.tip}
                      aria-pressed={decision === d.key}
                      onClick={() => {
                        if (decision !== d.key) onSetDecisionTag(d.key)
                      }}
                    >{d.label}</button>
                  ))
                })()}
              </div>

              <div className={styles['detail-search-actions']}>
                <button
                  className={`${styles['action-btn']} ${styles['detail-search-btn']}`}
                  data-keeps-overlay=""
                  onClick={onOpenScholarOverlay}
                  disabled={!selectedTitleOrText}
                  title={t('verification.openGoogleScholar')}
                >{t('verification.googleScholar')}</button>
                <button
                  className={`${styles['action-btn']} ${styles['detail-search-btn']}`}
                  data-keeps-overlay=""
                  onClick={onOpenGoogleOverlay}
                  disabled={!selectedTitleOrText}
                  title={t('verification.openGoogleSearch')}
                >{t('verification.googleSearch')}</button>
              </div>
              <div className={styles['section-title']}>{t('verification.databaseResults')}</div>

              {hasCompletedResult && r && (() => {
                const allResults = r.all_results ?? []
                const databasesSearched = r.databases_searched ?? []
                const dbList =
                  databasesSearched.includes('Google Scholar') && !enabledDatabases.includes('Google Scholar')
                    ? [...enabledDatabases, 'Google Scholar']
                    : enabledDatabases
                return (
                <>
                  {allResults.length > 0 ? (
                    <MatchCardCarousel
                      sourceId={selectedSourceId}
                      allResults={allResults}
                      selectedMatchDb={selectedMatchDb}
                      matchExpanded={matchExpanded}
                      onSelectMatchDb={onSelectMatchDb}
                      onToggleMatchExpanded={onToggleMatchExpanded}
                      onOpenOverlayWithUrl={onOpenOverlayWithUrl}
                    />
                  ) : (
                    <div className={styles['match-empty']}>{t('verification.noMatchFound')}</div>
                  )}

                  <div className={styles['detail-db-list']}>
                    {dbList.map(db => {
                      const match = allResults.find((m: MatchResult) => m.database === db)
                      const searched = databasesSearched.includes(db)
                      const dbCheck = selectedProgress?.checkedDbs.find(d => d.name === db)
                      const searchText = selectedParsedTitle || verifyTextForSelected || currentSource?.text || ''
                      const linkUrl = match?.search_url || dbCheck?.searchUrl || buildDbSearchUrl(db, searchText)
                      return (
                        <div key={db} className={styles['db-row']}>
                          <span className={`${styles['db-icon']} ${match && dbScoreIcon(match.score) === '~' ? styles['db-icon-mediocre'] : ''} ${!match && searched ? styles['db-icon-empty'] : ''}`} style={{ color: match ? dbScoreColor(match.score) : searched ? STATUS_HEX.neutral : '#d6d3d1' }}>
                            {match ? dbScoreIcon(match.score) : searched ? '\u2013' : '\u25CB'}
                          </span>
                          {linkUrl ? (
                            <button data-keeps-overlay="" className={`${styles['db-name']} ${styles['db-link']} ${!searched && !match ? styles['db-link-unsearched'] : ''}`} onClick={() => onOpenOverlayWithUrl(linkUrl)}>{db}</button>
                          ) : (
                            <span className={styles['db-name']}>{db}</span>
                          )}
                          {match ? (
                            <span className={styles['db-score']} style={{ color: dbScoreColor(match.score) }}>{Math.round(match.score * 100)}%</span>
                          ) : !searched ? (
                            <span className={`${styles['db-score']} ${styles['db-pending']}`}>--</span>
                          ) : null}
                        </div>
                      )
                    })}
                  </div>

                  {r.url_liveness && Object.keys(r.url_liveness).length > 0 && (
                    <div className={styles['detail-urls']}>
                      <div className={styles['section-title']}>{t('verification.urlStatus')}</div>
                      <ul className={styles['url-list']}>
                        {Object.entries(r.url_liveness).map(([url, alive]) => (
                          <li key={url} className={styles['url-item']}>
                            <span
                              className={styles['url-dot']}
                              style={{ background: alive ? STATUS_HEX.high : STATUS_HEX.low }}
                              title={alive ? t('verification.urlReachable') : t('verification.urlDead')}
                            />
                            <button data-keeps-overlay="" className={styles['url-link']} onClick={() => onOpenOverlayWithUrl(url)} title={url}>
                              {url.length > 50 ? url.slice(0, 50) + '\u2026' : url}
                            </button>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </>
                )
              })()}
            </>
          )
        })() : (
          <div className={styles['detail-empty']}>
            <p>{t('verification.selectSource')}</p>
          </div>
        )}
      </div>
    </aside>
  )
}
