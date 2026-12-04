import type React from 'react'
import { useTranslation } from 'react-i18next'
import styles from './VerificationPage.module.css'

interface ScholarOverlayPanelProps {
  scholarStatus: string
  browserOverlayHeight: number
  browserOverlayRef: React.RefObject<HTMLDivElement | null>
  browserWebviewRef: React.RefObject<any>
  browserOverlayUrl: string
  browserCurrentUrl: string
  browserCanGoBack: boolean
  browserCanGoForward: boolean
  isOverlayCollapsed: boolean
  browserZoomFactor: number
  overlayResizing: boolean
  findBarOpen: boolean
  findInputRef: React.RefObject<HTMLInputElement | null>
  findQuery: string
  findActive: number
  findTotal: number
  onStartOverlayResize: (e: React.MouseEvent<HTMLDivElement>) => void
  onEndOverlayResize: () => void
  onGoBack: () => void
  onGoForward: () => void
  onReload: () => void
  onMaximize: () => void
  onZoomOut: () => void
  onResetZoom: () => void
  onZoomIn: () => void
  onToggleFindBar: () => void
  onOpenExternal: (url: string) => void
  onClose: () => void
  onFindQueryChange: (next: string) => void
  onNavigateFind: (forward: boolean) => void
  onCloseFindBar: () => void
}

export function ScholarOverlayPanel({
  scholarStatus,
  browserOverlayHeight,
  browserOverlayRef,
  browserWebviewRef,
  browserOverlayUrl,
  browserCurrentUrl,
  browserCanGoBack,
  browserCanGoForward,
  isOverlayCollapsed,
  browserZoomFactor,
  overlayResizing,
  findBarOpen,
  findInputRef,
  findQuery,
  findActive,
  findTotal,
  onStartOverlayResize,
  onEndOverlayResize,
  onGoBack,
  onGoForward,
  onReload,
  onMaximize,
  onZoomOut,
  onResetZoom,
  onZoomIn,
  onToggleFindBar,
  onOpenExternal,
  onClose,
  onFindQueryChange,
  onNavigateFind,
  onCloseFindBar,
}: ScholarOverlayPanelProps) {
  const { t } = useTranslation()

  return (
    <div className={styles['scholar-overlay']} style={{ height: `${browserOverlayHeight}px` }} ref={browserOverlayRef}>
      {scholarStatus === 'captcha' && (
        <div className={styles['scholar-captcha-banner']}>
          {t('verification.scholarCaptchaBanner')}
        </div>
      )}
      <div className={styles['scholar-overlay-resizer']} onMouseDown={onStartOverlayResize} title={t('verification.browser.dragToResize')}>
        <span className={styles['scholar-overlay-resizer-line']} />
      </div>
      <div className={styles['scholar-overlay-header']}>
        <div className={styles['scholar-overlay-nav-actions']}>
          <button
            className={`${styles['action-btn']} ${styles['overlay-icon-btn']}`}
            onClick={onGoBack}
            disabled={!browserCanGoBack}
            title={t('verification.browser.back')}
            aria-label={t('verification.browser.back')}
          >
            <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M10.5 3.5L5.5 8l5 4.5" />
            </svg>
          </button>
          <button
            className={`${styles['action-btn']} ${styles['overlay-icon-btn']}`}
            onClick={onGoForward}
            disabled={!browserCanGoForward}
            title={t('verification.browser.forward')}
            aria-label={t('verification.browser.forward')}
          >
            <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M5.5 3.5L10.5 8l-5 4.5" />
            </svg>
          </button>
          <button
            className={`${styles['action-btn']} ${styles['overlay-icon-btn']}`}
            onClick={onReload}
            title={t('verification.browser.reload')}
            aria-label={t('verification.browser.reload')}
          >
            <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M13 4.5v3h-3" />
              <path d="M12.4 7.5A5 5 0 103.8 11" />
            </svg>
          </button>
        </div>
        <div className={styles['scholar-overlay-zoom-actions']}>
          {isOverlayCollapsed ? (
            <button
              className={`${styles['action-btn']} ${styles['overlay-icon-btn']}`}
              onClick={onMaximize}
              title={t('verification.browser.maximize')}
              aria-label={t('verification.browser.maximize')}
            >
              <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <polyline points="4,8.5 8,4.5 12,8.5" />
                <polyline points="4,12 8,8 12,12" />
              </svg>
            </button>
          ) : Math.abs(browserZoomFactor - 1) > 0.01 ? (
            <>
              <button
                className={`${styles['action-btn']} ${styles['overlay-zoom-btn']}`}
                onClick={onZoomOut}
                title={t('verification.browser.zoomOut')}
                aria-label={t('verification.browser.zoomOut')}
              >-</button>
              <button
                className={`${styles['action-btn']} ${styles['overlay-zoom-readout']}`}
                onClick={onResetZoom}
                title={t('verification.browser.resetZoom')}
                aria-label={t('verification.browser.resetZoom')}
              >{Math.round(browserZoomFactor * 100)}%</button>
              <button
                className={`${styles['action-btn']} ${styles['overlay-zoom-btn']}`}
                onClick={onZoomIn}
                title={t('verification.browser.zoomIn')}
                aria-label={t('verification.browser.zoomIn')}
              >+</button>
            </>
          ) : (
            <input
              type="text"
              className={styles['scholar-overlay-url-bar']}
              value={browserCurrentUrl || browserOverlayUrl}
              readOnly
              spellCheck={false}
              onFocus={(e) => e.currentTarget.select()}
              onMouseUp={(e) => e.stopPropagation()}
              title={browserCurrentUrl || browserOverlayUrl}
              aria-label={t('verification.browser.urlBar')}
            />
          )}
        </div>
        <div className={styles['scholar-overlay-actions']}>
          <button
            className={`${styles['action-btn']} ${styles['overlay-icon-btn']} ${findBarOpen ? styles['overlay-icon-btn-active'] : ''}`}
            onClick={onToggleFindBar}
            title={t('verification.browser.find')}
            aria-label={t('verification.browser.find')}
            aria-pressed={findBarOpen}
          >
            <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <circle cx="7" cy="7" r="3.5" />
              <path d="M9.6 9.6L13 13" />
            </svg>
          </button>
          <button
            className={`${styles['action-btn']} ${styles['overlay-icon-btn']}`}
            onClick={() => onOpenExternal(browserCurrentUrl || browserOverlayUrl)}
            title={t('verification.browser.openExternal')}
            aria-label={t('verification.browser.openExternal')}
          >
            <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M9 3.5h3.5V7" />
              <path d="M12.5 3.5L7 9" />
              <path d="M12 8.8V12a1 1 0 01-1 1H4a1 1 0 01-1-1V5a1 1 0 011-1h3.2" />
            </svg>
          </button>
          <button
            className={`${styles['action-btn']} ${styles['overlay-icon-btn']}`}
            onClick={onClose}
            title={t('verification.browser.close')}
            aria-label={t('verification.browser.close')}
          >
            <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M4.5 4.5l7 7" />
              <path d="M11.5 4.5l-7 7" />
            </svg>
          </button>
        </div>
      </div>
      <div className={styles['scholar-overlay-webview-wrap']}>
        <atfi-webview
          ref={browserWebviewRef}
          className={styles['scholar-overlay-webview']}
          src={browserOverlayUrl}
          partition="persist:scholar-panel"
          allowpopups="true"
        />
        {overlayResizing && (
          <div
            className={styles['webview-drag-shield']}
            data-webview-occluder=""
            onMouseUp={onEndOverlayResize}
          />
        )}
        {findBarOpen && (
          <div className={styles['find-bar']} role="search" data-webview-occluder="">
            <input
              ref={findInputRef}
              className={styles['find-input']}
              type="text"
              value={findQuery}
              onChange={(e) => onFindQueryChange(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault()
                  onNavigateFind(!e.shiftKey)
                } else if (e.key === 'Escape') {
                  e.preventDefault()
                  e.stopPropagation()
                  onCloseFindBar()
                }
              }}
              placeholder={t('verification.browser.findPlaceholder')}
              aria-label={t('verification.browser.findPlaceholder')}
              spellCheck={false}
              autoComplete="off"
            />
            <span className={`${styles['find-count']} ${findQuery && findTotal === 0 ? styles['find-count-empty'] : ''}`}>
              {findQuery ? `${findActive}/${findTotal}` : '0/0'}
            </span>
            <button
              type="button"
              className={`${styles['action-btn']} ${styles['find-btn']}`}
              onClick={() => onNavigateFind(false)}
              disabled={!findQuery || findTotal === 0}
              title={t('verification.browser.findPrev')}
              aria-label={t('verification.browser.findPrev')}
            >
              <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M2.5 11l5.5-5.5 5.5 5.5" />
              </svg>
            </button>
            <button
              type="button"
              className={`${styles['action-btn']} ${styles['find-btn']}`}
              onClick={() => onNavigateFind(true)}
              disabled={!findQuery || findTotal === 0}
              title={t('verification.browser.findNext')}
              aria-label={t('verification.browser.findNext')}
            >
              <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M2.5 5l5.5 5.5 5.5-5.5" />
              </svg>
            </button>
            <button
              type="button"
              className={`${styles['action-btn']} ${styles['find-btn']}`}
              onClick={onCloseFindBar}
              title={t('verification.browser.findClose')}
              aria-label={t('verification.browser.findClose')}
            >
              <svg className={styles['overlay-icon']} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M3 3l10 10" />
                <path d="M13 3l-10 10" />
              </svg>
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
