import { useEffect, useMemo, useRef, useState } from 'react'
import type React from 'react'
import type { SourceRectangle, VerificationResult } from '../../api/types'
import type { ExclusionInfo } from '../../verification/exclusion'
import { sanitizeSourceText } from '../../utils/source-text'
import { SourceCard, type SourceCardActions } from './SourceCard'
import styles from './VerificationPage.module.css'

export interface DisplayedSourceCardItem {
  source: SourceRectangle
  result: VerificationResult | undefined
  enabled: boolean
  exclusion: ExclusionInfo
}

interface VirtualizedSourceListProps {
  cards: DisplayedSourceCardItem[]
  cardListRef: React.RefObject<HTMLDivElement | null>
  scrollToCardRef: React.MutableRefObject<((id: string, behavior?: ScrollBehavior, align?: 'center' | 'start') => void) | null>
  selectedSourceId: string | null
  dropTargetIdx: number | null
  dragSourceId: string | null
  verifyTexts: Record<string, string>
  sourceOriginalTexts: Record<string, string>
  enabledDatabases: string[]
  browserOverlayOpen: boolean
  cardActions: SourceCardActions
}

const VIRTUALIZE_THRESHOLD = 40
const DEFAULT_CARD_HEIGHT = 128
const CARD_GAP = 8
const OVERSCAN_PX = 600

export function VirtualizedSourceList({
  cards,
  cardListRef,
  scrollToCardRef,
  selectedSourceId,
  dropTargetIdx,
  dragSourceId,
  verifyTexts,
  sourceOriginalTexts,
  enabledDatabases,
  browserOverlayOpen,
  cardActions,
}: VirtualizedSourceListProps) {
  const shouldVirtualize = cards.length > VIRTUALIZE_THRESHOLD
  const heightsRef = useRef<Map<string, number>>(new Map())
  const cardNodesRef = useRef<Map<string, HTMLDivElement>>(new Map())
  const nodeToIdRef = useRef<WeakMap<Element, string>>(new WeakMap())
  const cardResizeObserverRef = useRef<ResizeObserver | null>(null)
  const [scrollTop, setScrollTop] = useState(0)
  const [viewportHeight, setViewportHeight] = useState(800)
  const [measureTick, setMeasureTick] = useState(0)

  // Shared ResizeObserver to track mounted card heights (including dynamic
  // textarea auto-resize and progress bars) without forcing layout reads on
  // every render.
  useEffect(() => {
    if (!shouldVirtualize) return
    const ro = new ResizeObserver((entries) => {
      let changed = false
      for (const entry of entries) {
        const id = nodeToIdRef.current.get(entry.target)
        if (!id) continue
        const measured = (entry.target as HTMLElement).offsetHeight
        if (measured > 0) {
          const prev = heightsRef.current.get(id)
          if (prev === undefined || Math.abs(prev - measured) > 1) {
            heightsRef.current.set(id, measured)
            changed = true
          }
        }
      }
      if (changed) setMeasureTick(t => t + 1)
    })
    cardResizeObserverRef.current = ro
    for (const node of cardNodesRef.current.values()) {
      ro.observe(node)
    }
    return () => {
      ro.disconnect()
      cardResizeObserverRef.current = null
    }
  }, [shouldVirtualize])

  // Prune stale height entries when switching PDFs or filtering down.
  useEffect(() => {
    if (heightsRef.current.size === 0) return
    const activeIds = new Set(cards.map(c => c.source.id))
    for (const id of heightsRef.current.keys()) {
      if (!activeIds.has(id)) heightsRef.current.delete(id)
    }
  }, [cards])

  // Track scrollTop and viewport height of the card list when virtualizing.
  useEffect(() => {
    const el = cardListRef.current
    if (!el || !shouldVirtualize) return
    setViewportHeight(el.clientHeight || 800)
    setScrollTop(el.scrollTop)

    let rafId = 0
    const onScroll = () => {
      if (rafId) return
      rafId = requestAnimationFrame(() => {
        rafId = 0
        setScrollTop(el.scrollTop)
      })
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.contentRect.height > 0) {
          setViewportHeight(entry.contentRect.height)
        }
      }
    })
    ro.observe(el)
    return () => {
      if (rafId) cancelAnimationFrame(rafId)
      el.removeEventListener('scroll', onScroll)
      ro.disconnect()
    }
  }, [cardListRef, shouldVirtualize])

  // Compute cumulative Y offsets for each card using measured heights (falling
  // back to DEFAULT_CARD_HEIGHT for unmeasured off-screen cards). Depends on
  // measureTick (not scrollTop) so scrolling doesn't rebuild offsets every frame.
  const layout = useMemo(() => {
    const offsets = new Float64Array(cards.length)
    let y = 0
    for (let i = 0; i < cards.length; i++) {
      offsets[i] = y
      const h = heightsRef.current.get(cards[i].source.id) ?? DEFAULT_CARD_HEIGHT
      y += h + (i < cards.length - 1 ? CARD_GAP : 0)
    }
    return { offsets, totalHeight: y }
  }, [cards, measureTick])

  // Register imperative scroll-by-id helper so scrollCardIntoView can jump to
  // cards that are currently virtualized out of the DOM.
  useEffect(() => {
    scrollToCardRef.current = (
      id: string,
      behavior: ScrollBehavior = 'smooth',
      align: 'center' | 'start' = 'center',
    ) => {
      const el = cardListRef.current
      if (!el) return
      const idx = cards.findIndex(c => c.source.id === id)
      if (idx === -1) return
      const h = heightsRef.current.get(id) ?? DEFAULT_CARD_HEIGHT
      const targetTop = align === 'start'
        ? Math.max(0, layout.offsets[idx] - 2)
        : Math.max(0, layout.offsets[idx] - (el.clientHeight - h) / 2)
      el.scrollTo({ top: targetTop, behavior })
    }
    return () => {
      scrollToCardRef.current = null
    }
  }, [cards, cardListRef, layout, scrollToCardRef])

  // Wrap registerRef so each mounted card is observed for height changes.
  const wrappedActions = useMemo<SourceCardActions>(() => {
    if (!shouldVirtualize) return cardActions
    return {
      ...cardActions,
      registerRef: (id, el) => {
        cardActions.registerRef(id, el)
        const prevNode = cardNodesRef.current.get(id)
        if (prevNode && prevNode !== el) {
          cardResizeObserverRef.current?.unobserve(prevNode)
          cardNodesRef.current.delete(id)
        }
        if (el) {
          cardNodesRef.current.set(id, el)
          nodeToIdRef.current.set(el, id)
          cardResizeObserverRef.current?.observe(el)
        }
      },
    }
  }, [cardActions, shouldVirtualize])

  let startIdx = 0
  let endIdx = cards.length - 1
  let topSpacer = 0
  let bottomSpacer = 0

  if (shouldVirtualize && cards.length > 0) {
    const minY = Math.max(0, scrollTop - OVERSCAN_PX)
    const maxY = scrollTop + viewportHeight + OVERSCAN_PX

    // Binary search for first card whose bottom >= minY.
    let lo = 0
    let hi = cards.length - 1
    while (lo < hi) {
      const mid = (lo + hi) >> 1
      const h = heightsRef.current.get(cards[mid].source.id) ?? DEFAULT_CARD_HEIGHT
      if (layout.offsets[mid] + h < minY) lo = mid + 1
      else hi = mid
    }
    startIdx = lo

    endIdx = startIdx
    while (endIdx < cards.length - 1 && layout.offsets[endIdx] < maxY) {
      endIdx++
    }

    // Subtract CARD_GAP from spacers because .card-list uses CSS flex `gap: 8px`,
    // which already inserts one CARD_GAP between each spacer and the adjacent card.
    topSpacer = startIdx > 0 ? Math.max(0, layout.offsets[startIdx] - CARD_GAP) : 0
    const lastH = heightsRef.current.get(cards[endIdx].source.id) ?? DEFAULT_CARD_HEIGHT
    const renderedBottom = layout.offsets[endIdx] + lastH
    bottomSpacer = endIdx < cards.length - 1
      ? Math.max(0, layout.totalHeight - renderedBottom - CARD_GAP)
      : 0
  }

  const visibleSlice = shouldVirtualize ? cards.slice(startIdx, endIdx + 1) : cards

  return (
    <div className={styles['card-list']} ref={cardListRef} data-scrollable>
      {topSpacer > 0 && <div style={{ height: `${topSpacer}px`, flexShrink: 0 }} aria-hidden="true" />}
      {visibleSlice.map((card, offset) => {
        const idx = shouldVirtualize ? startIdx + offset : offset
        const id = card.source.id
        const edited = verifyTexts[id]
        const original = sourceOriginalTexts[id]
        return (
          <SourceCard
            key={id}
            source={card.source}
            result={card.result}
            idx={idx}
            isSelected={selectedSourceId === id}
            isMuaf={card.exclusion.excluded}
            enabled={card.enabled}
            exclusionReason={card.exclusion.excluded ? card.exclusion.reason : undefined}
            isDropTarget={dropTargetIdx === idx && dragSourceId !== id}
            text={edited ?? sanitizeSourceText(card.source.text)}
            showReset={edited != null && original != null && edited !== original}
            enabledDatabases={enabledDatabases}
            dragDisabled={browserOverlayOpen}
            actions={wrappedActions}
          />
        )
      })}
      {bottomSpacer > 0 && <div style={{ height: `${bottomSpacer}px`, flexShrink: 0 }} aria-hidden="true" />}
    </div>
  )
}
