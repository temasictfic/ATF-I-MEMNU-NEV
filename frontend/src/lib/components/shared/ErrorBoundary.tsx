import { Component, type ErrorInfo, type ReactNode } from 'react'

interface Props {
  children: ReactNode
}

interface State {
  hasError: boolean
  error: unknown
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { hasError: false, error: null }

  static getDerivedStateFromError(error: unknown): State {
    return { hasError: true, error }
  }

  componentDidCatch(error: unknown, info: ErrorInfo): void {
    console.error('[ErrorBoundary] Unhandled render error:', error, info.componentStack)
  }

  render(): ReactNode {
    const { hasError, error } = this.state
    if (!hasError) return this.props.children

    const isTr = (document.documentElement.lang || '').toLowerCase().startsWith('tr')
    const message = error instanceof Error ? (error.message || String(error)) : String(error)
    return (
      <div
        role="alert"
        style={{
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          minHeight: '100vh',
          padding: '24px',
          background: 'var(--bg-primary, #0f172a)',
          color: 'var(--text-primary, #f8fafc)',
          textAlign: 'center',
          gap: '12px',
        }}
      >
        <h2 style={{ margin: 0, fontSize: '1.1rem' }}>
          {isTr ? 'Beklenmeyen bir arayüz hatası oluştu' : 'An unexpected UI error occurred'}
        </h2>
        <pre
          style={{
            margin: 0,
            maxWidth: '640px',
            overflow: 'auto',
            padding: '10px 14px',
            borderRadius: '6px',
            background: 'rgba(0, 0, 0, 0.35)',
            fontSize: '0.82rem',
            textAlign: 'left',
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}
        >
          {message}
        </pre>
        <div style={{ display: 'flex', gap: '8px' }}>
          <button
            type="button"
            onClick={() => this.setState({ hasError: false, error: null })}
            style={{
              padding: '8px 16px',
              borderRadius: '6px',
              border: '1px solid rgba(148, 163, 184, 0.4)',
              background: 'rgba(148, 163, 184, 0.16)',
              color: 'inherit',
              cursor: 'pointer',
              fontSize: '0.9rem',
            }}
          >
            {isTr ? 'Tekrar Dene' : 'Try again'}
          </button>
          <button
            type="button"
            onClick={() => window.location.reload()}
            style={{
              padding: '8px 16px',
              borderRadius: '6px',
              border: '1px solid rgba(148, 163, 184, 0.4)',
              background: 'rgba(59, 130, 246, 0.2)',
              color: 'inherit',
              cursor: 'pointer',
              fontSize: '0.9rem',
            }}
          >
            {isTr ? 'Yeniden Yükle' : 'Reload'}
          </button>
        </div>
      </div>
    )
  }
}
