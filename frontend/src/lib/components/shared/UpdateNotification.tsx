import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import styles from './UpdateNotification.module.css'
import { hostAPI } from '../../host/bridge'
import type { ModelStatus, UpdateAvailablePayload, UpdateProgressPayload } from '../../host/bridge'

type UpdateStage = 'hidden' | 'available' | 'downloading' | 'ready' | 'error'

/**
 * Header status pill. It shows the app-update flow (driven by the Python
 * updater, formerly electron-updater). When no update is pending, it also
 * shows background downloads for the citation NER and exclusion models.
 */
function combineModelStatuses(ner: ModelStatus, exclusion: ModelStatus): ModelStatus {
  const downloading = [ner, exclusion].filter((s) => s.state === 'downloading')
  if (downloading.length > 0) {
    const totalBytes = downloading.reduce((sum, s) => sum + (Number(s.totalBytes) || 0), 0)
    const receivedBytes = downloading.reduce((sum, s) => sum + (Number(s.receivedBytes) || 0), 0)
    const percent =
      totalBytes > 0
        ? (receivedBytes * 100) / totalBytes
        : downloading.reduce((sum, s) => sum + (Number(s.percent) || 0), 0) / downloading.length
    return { state: 'downloading', percent, receivedBytes, totalBytes }
  }
  if (ner.state === 'verifying' || exclusion.state === 'verifying') {
    return { state: 'verifying' }
  }
  if (ner.state === 'error') return ner
  if (exclusion.state === 'error') return exclusion
  return { state: 'ready' }
}

export default function UpdateNotification() {
  const { t } = useTranslation()
  const [stage, setStage] = useState<UpdateStage>('hidden')
  const [version, setVersion] = useState('')
  const [progressPercent, setProgressPercent] = useState(0)
  const [errorMessage, setErrorMessage] = useState('')
  const [model, setModel] = useState<ModelStatus>({ state: 'ready' })
  const [exclusionModel, setExclusionModel] = useState<ModelStatus>({ state: 'ready' })
  // After the user dismisses an in-flight download, late progress/downloaded
  // events must not pop the card back up (they used to). A new
  // "update available" announcement re-arms it.
  const dismissedRef = useRef(false)

  useEffect(() => {
    let cancelled = false
    let sawUpdateEvent = false
    let sawModelEvent = false
    let sawExclusionModelEvent = false

    const offAvailable = hostAPI.onUpdateAvailable((info: UpdateAvailablePayload) => {
      sawUpdateEvent = true
      dismissedRef.current = false
      setVersion(info.version)
      setProgressPercent(0)
      setErrorMessage('')
      setStage('available')
    })

    const offProgress = hostAPI.onUpdateProgress((progress: UpdateProgressPayload) => {
      sawUpdateEvent = true
      if (dismissedRef.current) return
      setProgressPercent(Math.max(0, Math.min(100, Number(progress.percent || 0))))
      setErrorMessage('')
      setStage('downloading')
    })

    const offDownloaded = hostAPI.onUpdateDownloaded(() => {
      sawUpdateEvent = true
      if (dismissedRef.current) return
      setStage('ready')
    })

    const offError = hostAPI.onUpdateError((message: string) => {
      sawUpdateEvent = true
      if (dismissedRef.current) return
      setErrorMessage(message || '')
      setStage('error')
    })

    // Clear a stale error banner if a later check confirms we're up to date.
    // Don't disrupt an active 'available'/'downloading'/'ready' flow.
    const offNotAvailable = hostAPI.onUpdateNotAvailable(() => {
      sawUpdateEvent = true
      setStage((prev) => (prev === 'error' ? 'hidden' : prev))
    })

    const offModel = hostAPI.onModelStatus((next: ModelStatus) => {
      sawModelEvent = true
      setModel(next)
    })

    const offExclusionModel = hostAPI.onExclusionModelStatus((next: ModelStatus) => {
      sawExclusionModelEvent = true
      setExclusionModel(next)
    })

    // Events can predate this component (the startup check may fire before
    // the WebSocket connects), so replay the host's current state once.
    void hostAPI
      .getUpdateState()
      .then((state) => {
        if (cancelled || sawUpdateEvent || !state || dismissedRef.current) return
        if (state.version) setVersion(state.version)
        if (typeof state.percent === 'number') setProgressPercent(state.percent)
        if (state.error) setErrorMessage(state.error)
        if (['available', 'downloading', 'ready', 'error'].includes(state.stage)) {
          setStage(state.stage as UpdateStage)
        }
      })
      .catch(() => {})
    void hostAPI
      .getModelStatus()
      .then((next) => {
        if (cancelled || sawModelEvent) return
        setModel(next)
      })
      .catch(() => {})
    void hostAPI
      .getExclusionModelStatus()
      .then((next) => {
        if (cancelled || sawExclusionModelEvent) return
        setExclusionModel(next)
      })
      .catch(() => {})

    return () => {
      cancelled = true
      offAvailable()
      offProgress()
      offDownloaded()
      offError()
      offNotAvailable()
      offModel()
      offExclusionModel()
    }
  }, [])

  const hide = () => setStage('hidden')

  if (stage === 'hidden') {
    return <ModelStatusCard status={combineModelStatuses(model, exclusionModel)} />
  }

  const baseLabel = (() => {
    if (stage === 'available') return version ? t('update.availableWithVersion', { version }) : t('update.availableGeneric')
    if (stage === 'downloading') return `${progressPercent.toFixed(1)}%`
    if (stage === 'ready') return t('update.ready')
    if (stage === 'error') return errorMessage || t('update.failed')
    return ''
  })()

  const hoverAction = (() => {
    if (stage === 'available') {
      return (
        <button
          type="button"
          className={styles['primary-btn']}
          onClick={() => {
            setStage('downloading')
            hostAPI.downloadUpdate()
          }}
        >
          {t('update.download')}
        </button>
      )
    }
    if (stage === 'downloading') {
      return (
        <button
          type="button"
          className={styles['secondary-btn']}
          onClick={() => {
            dismissedRef.current = true
            hostAPI.cancelUpdate()
            hide()
          }}
        >
          {t('update.dismiss')}
        </button>
      )
    }
    if (stage === 'ready') {
      return (
        <button type="button" className={styles['primary-btn']} onClick={() => hostAPI.installUpdate()}>
          {t('update.restart')}
        </button>
      )
    }
    if (stage === 'error') {
      return (
        <button
          type="button"
          className={styles['secondary-btn']}
          onClick={() => {
            setErrorMessage('')
            hide()
          }}
        >
          {t('update.dismiss')}
        </button>
      )
    }
    return null
  })()

  return (
    <aside className={styles['update-card']} role="status" aria-live="polite">
      <span className={`${styles['status-dot']} ${styles[`dot-${stage}`]}`} aria-hidden="true" />
      <div className={styles['hover-area']}>
        <span className={styles['base-label']}>{baseLabel}</span>
        {hoverAction && <div className={styles['hover-action']}>{hoverAction}</div>}
      </div>

      {stage === 'available' && (
        <button
          type="button"
          className={styles['close-btn']}
          aria-label={t('update.dismissAria')}
          onClick={() => {
            dismissedRef.current = true
            hide()
          }}
        >
          ×
        </button>
      )}
    </aside>
  )
}

function ModelStatusCard({ status }: { status: ModelStatus }) {
  const { t } = useTranslation()
  if (status.state === 'ready' || status.state === 'missing') return null

  const label =
    status.state === 'downloading'
      ? t('model.downloading', { percent: (Number(status.percent) || 0).toFixed(0) })
      : status.state === 'verifying'
        ? t('model.verifying')
        : t('model.failed')

  return (
    <aside
      className={styles['update-card']}
      role="status"
      aria-live="polite"
      title={status.state === 'error' ? status.message : t('model.tooltip')}
    >
      <span
        className={`${styles['status-dot']} ${styles[status.state === 'error' ? 'dot-error' : 'dot-model']}`}
        aria-hidden="true"
      />
      <div className={styles['hover-area']}>
        <span className={styles['base-label']}>{label}</span>
        {status.state === 'error' && (
          <div className={styles['hover-action']}>
            <button type="button" className={styles['primary-btn']} onClick={() => hostAPI.retryModelDownload()}>
              {t('model.retry')}
            </button>
          </div>
        )}
      </div>
    </aside>
  )
}
