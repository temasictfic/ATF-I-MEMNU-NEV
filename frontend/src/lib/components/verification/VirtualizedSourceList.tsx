import { useEffect, useMemo, useRef, useState } from 'react'
import type React from 'react'
import type { DbCheckEntry, SourceRectangle, VerificationResult } from '../../api/types'
import type { ExclusionInfo } from '../../verification/exclusion'
import { sanitizeSourceText } from '../../utils/source-text'
import { SourceCard, type SourceCardActions } from './SourceCard'
import styles from './VerificationPage.module.css'

export interface DisplayedSourceCardItem {
  source: SourceRectangle
  result: VerificationResult | undefined
  progress: { currentDb: string | null; checkedDbs: DbCheckEntry[] } | undefined
  enabled: boolean
  exclusion: ExclusionInfo
}

interface VirtualizedSourceListProps {
  cards: DisplayedSourceCardItem[]
  cardListRef: React.RefObject<HTMLDivElement | null>
  scrollToCardRef: React.MutableRefObject<((id: string, behavior?: ScrollBehavior) => void) | null>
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
  const [scrollTop, setScrollTop] = useState(0)
  const [viewportHeight, setViewportHeight] = useState(800)
  const [, setMeasureTick] = useState(0)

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
        setViewportHeight(entry.contentRect.height || 800)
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
  // back to DEFAULT_CARD_HEIGHT for unmeasured off-screen cards).
  const layout = useMemo(() => {
    const offsets = new Float64Array(cards.length)
    let y = 0
    for (let i = 0; i < cards.length; i++) {
      offsets[i] = y
      const h = heightsRef.current.get(cards[i].source.id) ?? DEFAULT_CARD_HEIGHT
      y += h + (i < cards.length - 1 ? CARD_GAP : 0)
    }
    return { offsets, totalHeight: y }
  }, [cards, scrollTop, viewportHeight])

  // Register imperative scroll-by-id helper so scrollCardIntoView can jump to
  // cards that are currently virtualized out of the DOM.
  useEffect(() => {
    scrollToCardRef.current = (id: string, behavior: ScrollBehavior = 'smooth') => {
      const el = cardListRef.current
      if (!el) return
      const idx = cards.findIndex(c => c.source.id === id)
      if (idx === -1) return
      const h = heightsRef.current.get(id) ?? DEFAULT_CARD_HEIGHT
      const targetTop = Math.max(0, layout.offsets[idx] - (el.clientHeight - h) / 2)
      el.scrollTo({ top: targetTop, behavior })
    }
    return () => {
      scrollToCardRef.current = null
    }
  }, [cards, cardListRef, layout, scrollToCardRef])

  // Wrap registerRef so each rendered card's actual height is recorded on mount.
  const wrappedActions = useMemo<SourceCardActions>(() => {
    if (!shouldVirtualize) return cardActions
    return {
      ...cardActions,
      registerRef: (id, el) => {
        cardActions.registerRef(id, el)
        if (el) {
          const measured = el.offsetHeight
          if (measured > 0) {
            const prev = heightsRef.current.get(id)
            if (prev === undefined || Math.abs(prev - measured) > 2) {
              heightsRef.current.set(id, measured)
              setMeasureTick(t => t + 1)
            }
          }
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

    // Include selectedSourceId if it's adjacent/active so focus isn't lost.
    topSpacer = layout.offsets[startIdx]
    const lastH = heightsRef.current.get(cards[endIdx].source.id) ?? DEFAULT_CARD_HEIGHT
    const renderedBottom = layout.offsets[endIdx] + lastH
    bottomSpacer = Math.max(0, layout.totalHeight - renderedBottom)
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
            progress={card.progress}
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
