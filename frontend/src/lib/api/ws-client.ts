import type { WsEvent } from './types'
import { getBackendWsUrl } from './backend-endpoint'

type WsHandler = (data: Record<string, unknown>) => void

class WebSocketClient {
  private ws: WebSocket | null = null
  private handlers = new Map<string, Set<WsHandler>>()
  private reconnectDelay = 1000
  private maxReconnectDelay = 30000
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private url = ''
  // Set by disconnect() so the next onclose doesn't kick off a reconnect.
  // A subsequent connect() resets it. Without this, app teardown / explicit
  // disconnect attempts would race against the auto-reconnect timer.
  private intentionalClose = false

  connect(): void {
    if (this.ws?.readyState === WebSocket.OPEN || this.ws?.readyState === WebSocket.CONNECTING) return
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }

    this.intentionalClose = false
    this.connectInternal()
  }

  // Synchronous now that the endpoint is injected at boot. The old version
  // awaited the port lookup between the "already connecting?" check and
  // `new WebSocket`, so a second connect() (or a disconnect()) during that
  // await could create a duplicate or orphaned socket.
  private connectInternal(): void {
    try {
      this.url = getBackendWsUrl()
      const socket = new WebSocket(this.url)
      this.ws = socket

      socket.onopen = () => {
        if (socket !== this.ws) return
        console.log('%c[WS] Connected', 'color: #22c55e; font-weight: bold')
        this.reconnectDelay = 1000
        this.emit('ws:connected', {})
      }

      socket.onmessage = (event) => {
        if (socket !== this.ws) return
        try {
          const msg = JSON.parse(event.data) as Partial<WsEvent> | null
          if (!msg || typeof msg.type !== 'string' || !msg.data || typeof msg.data !== 'object') {
            console.warn('[WS] Ignoring malformed message:', msg)
            return
          }
          this.emit(msg.type, msg.data as Record<string, unknown>)
        } catch (e) {
          console.error('[WS] Parse error:', e)
        }
      }

      socket.onclose = (ev) => {
        if (socket !== this.ws) return
        console.log('%c[WS] Disconnected', 'color: #ef4444; font-weight: bold', `code=${ev.code}`)
        this.emit('ws:disconnected', {})
        if (!this.intentionalClose) {
          this.scheduleReconnect()
        }
      }

      socket.onerror = (err) => {
        if (socket !== this.ws) return
        console.error('%c[WS] Error:', 'color: #ef4444; font-weight: bold', err)
      }
    } catch (e) {
      console.error('[WS] Connection failed:', e)
      if (!this.intentionalClose) {
        this.scheduleReconnect()
      }
    }
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer) return
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      this.reconnectDelay = Math.min(this.reconnectDelay * 2, this.maxReconnectDelay)
      this.connect()
    }, this.reconnectDelay)
  }

  on(event: string, handler: WsHandler): () => void {
    if (!this.handlers.has(event)) {
      this.handlers.set(event, new Set())
    }
    this.handlers.get(event)!.add(handler)
    return () => {
      this.handlers.get(event)?.delete(handler)
    }
  }

  private emit(event: string, data: Record<string, unknown>): void {
    this.handlers.get(event)?.forEach(handler => {
      try {
        handler(data)
      } catch (e) {
        console.error(`[WS] Handler error for ${event}:`, e)
      }
    })
  }

  disconnect(): void {
    this.intentionalClose = true
    this.reconnectDelay = 1000
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    if (this.ws) {
      const socket = this.ws
      this.ws = null
      socket.onopen = null
      socket.onmessage = null
      socket.onclose = null
      socket.onerror = null
      socket.close()
    }
  }
}

export const wsClient = new WebSocketClient()
