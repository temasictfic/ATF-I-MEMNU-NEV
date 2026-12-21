import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type React from 'react'
import type { SourceRectangle, VerificationResult } from '../../api/types'
import type { ExclusionInfo } from '../../verification/exclusion'
import {
  computeDomScrollTarget,
  computeEstimatedScrollTarget,
  isCardAlignedInViewport,
  type DomScrollGeometry,
  type ScrollAlign,
} from '../../verification/scrollTarget'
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
  scrollToCardRef: React.MutableRefObject<((id: string, behavior?: ScrollBehavior, align?: ScrollAlign) => void) | null>
  selectedSourceId: string | null
  dropTargetIdx: number | null
  dragSourceId: string | null
  verifyTexts: Record<string, string>
  sourceOriginalTexts: Record<string, string>
  enabledDatabases: string[]
  browserOverlayOpen: boolean
  cardActions: SourceCardActions
  emptyState?: React.ReactNode
}

const VIRTUALIZE_THRESHOLD = 40
const DEFAULT_CARD_HEIGHT = 112
const CARD_GAP = 8
const OVERSCAN_PX = 600
const CONVERGE_TOLERANCE_PX = 2
const CONVERGE_SETTLE_FRAMES = 3
const CONVERGE_MAX_FRAMES = 24
const SMOOTH_VERIFY_MAX_FRAMES = 90

type ActiveJump =
  | {
      id: string
      align: ScrollAlign
      mode: 'converge'
      framesLeft: number
      settledFrames: number
    }
  | {
      id: string
      align: ScrollAlign
      mode: 'smooth-verify'
      lastScrollTop: number
      idleFrames: number
      framesLeft: number
    }

function readDomGeometry(el: HTMLDivElement, node: HTMLDivElement): DomScrollGeometry {
  const listRect = el.getBoundingClientRect()
  const cardRect = node.getBoundingClientRect()
  return {
    listTop: listRect.top,
    listBottom: listRect.bottom,
    listClientHeight: el.clientHeight,
    listScrollHeight: el.scrollHeight,
    listScrollTop: el.scrollTop,
    cardTop: cardRect.top,
    cardBottom: cardRect.bottom,
    cardHeight: cardRect.height,
  }
}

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
  emptyState,
}: VirtualizedSourceListProps) {
  const shouldVirtualize = cards.length > VIRTUALIZE_THRESHOLD
  const heightsRef = useRef<Map<string, number>>(new Map())
  const cardNodesRef = useRef<Map<string, HTMLDivElement>>(new Map())
  const nodeToIdRef = useRef<WeakMap<Element, string>>(new WeakMap())
  const cardResizeObserverRef = useRef<ResizeObserver | null>(null)
  const [scrollTop, setScrollTop] = useState(0)
  const scrollTopRef = useRef(0)
  scrollTopRef.current = scrollTop
  const [viewportHeight, setViewportHeight] = useState(800)
  const [measureTick, setMeasureTick] = useState(0)

  const cardsRef = useRef(cards)
  cardsRef.current = cards
  const shouldVirtualizeRef = useRef(shouldVirtualize)
  shouldVirtualizeRef.current = shouldVirtualize

  const activeJumpRef = useRef<ActiveJump | null>(null)
  const jumpRafRef = useRef<number>(0)

  const cancelActiveJump = useCallback(() => {
    activeJumpRef.current = null
    if (jumpRafRef.current) {
      cancelAnimationFrame(jumpRafRef.current)
      jumpRafRef.current = 0
    }
  }, [])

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
    if (!activeJumpRef.current) {
      scrollTopRef.current = el.scrollTop
      setScrollTop(el.scrollTop)
    }

    let rafId = 0
    const onScroll = () => {
      if (rafId) return
      rafId = requestAnimationFrame(() => {
        rafId = 0
        scrollTopRef.current = el.scrollTop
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

  // Cancel any programmatic jump immediately if the user manually scrolls.
  useEffect(() => {
    const el = cardListRef.current
    if (!el) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (
        e.key === 'ArrowUp' ||
        e.key === 'ArrowDown' ||
        e.key === 'PageUp' ||
        e.key === 'PageDown' ||
        e.key === 'Home' ||
        e.key === 'End'
      ) {
        cancelActiveJump()
      }
    }
    const onScrollToTop = (e: Event) => {
      e.preventDefault()
      cancelActiveJump()
      const firstId = cardsRef.current[0]?.source.id
      if (!shouldVirtualizeRef.current || !firstId || cardNodesRef.current.has(firstId)) {
        el.scrollTo({ top: 0, behavior: 'smooth' })
        return
      }
      // When scrolled far down in a virtualized list, smooth-scrolling across
      // unmeasured cards shifts topSpacer mid-animation and can stop short of
      // the top. Jump directly to 0 so the top slice mounts with topSpacer = 0.
      el.scrollTop = 0
      scrollTopRef.current = 0
      setScrollTop(0)
    }
    el.addEventListener('atfi:scroll-to-top', onScrollToTop)
    el.addEventListener('wheel', cancelActiveJump, { passive: true })
    el.addEventListener('pointerdown', cancelActiveJump, { passive: true })
    el.addEventListener('touchstart', cancelActiveJump, { passive: true })
    el.addEventListener('keydown', onKeyDown)
    return () => {
      el.removeEventListener('atfi:scroll-to-top', onScrollToTop)
      el.removeEventListener('wheel', cancelActiveJump)
      el.removeEventListener('pointerdown', cancelActiveJump)
      el.removeEventListener('touchstart', cancelActiveJump)
      el.removeEventListener('keydown', onKeyDown)
      cancelActiveJump()
    }
  }, [cardListRef, cancelActiveJump])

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

  const layoutRef = useRef(layout)
  layoutRef.current = layout

  // Keep React's scrollTop in sync if the browser clamped el.scrollTop after
  // switching to a shorter PDF or filtering the list down.
  useEffect(() => {
    const el = cardListRef.current
    if (!el || !shouldVirtualize || activeJumpRef.current) return
    if (Math.abs(el.scrollTop - scrollTopRef.current) > 1) {
      scrollTopRef.current = el.scrollTop
      setScrollTop(el.scrollTop)
    }
  }, [cards, shouldVirtualize, layout.totalHeight, cardListRef])

  // Register imperative scroll-by-id helper.
  //
  // Why two phases for virtualized lists:
  // A single smooth `scrollTo` to an estimated offset misses unmounted cards on
  // the first click because intermediate cards mount and measure along the way,
  // shifting `topSpacer` by hundreds/thousands of pixels while the scroll keeps
  // heading to the stale offset. Instead:
  // - If the target card is unmounted, jump immediately to its estimated offset
  //   and force `scrollTop` state so it mounts on the very next render, then
  //   converge onto its real DOM bounding box once ResizeObserver settles.
  // - If the target card is already mounted, scroll directly to its exact DOM
  //   position (smooth when requested) and, when virtualized, verify the landing
  //   after the smooth scroll stops in case newly mounted cards shifted it.
  useLayoutEffect(() => {
    const computeEstimatedForIdx = (
      el: HTMLDivElement,
      idx: number,
      id: string,
      align: ScrollAlign,
    ): number => {
      const paddingTop = parseFloat(getComputedStyle(el).paddingTop) || 0
      const itemHeight = heightsRef.current.get(id) ?? DEFAULT_CARD_HEIGHT
      return computeEstimatedScrollTarget({
        itemOffset: layoutRef.current.offsets[idx] ?? 0,
        itemHeight,
        listPaddingTop: paddingTop,
        listClientHeight: el.clientHeight,
        totalContentHeight: layoutRef.current.totalHeight,
        align,
      })
    }

    const scheduleStep = () => {
      if (jumpRafRef.current) cancelAnimationFrame(jumpRafRef.current)
      jumpRafRef.current = requestAnimationFrame(stepActiveJump)
    }

    const stepActiveJump = () => {
      jumpRafRef.current = 0
      const jump = activeJumpRef.current
      const el = cardListRef.current
      if (!jump || !el || el.clientHeight <= 0) {
        cancelActiveJump()
        return
      }

      const idx = cardsRef.current.findIndex(c => c.source.id === jump.id)
      if (idx === -1) {
        cancelActiveJump()
        return
      }

      jump.framesLeft--
      if (jump.framesLeft <= 0) {
        cancelActiveJump()
        return
      }

      if (jump.mode === 'smooth-verify') {
        const curTop = el.scrollTop
        if (Math.abs(curTop - jump.lastScrollTop) > 0.5) {
          jump.lastScrollTop = curTop
          jump.idleFrames = 0
          scheduleStep()
          return
        }
        jump.idleFrames++
        if (jump.idleFrames < 2) {
          scheduleStep()
          return
        }
        const node = cardNodesRef.current.get(jump.id)
        if (node && el.contains(node)) {
          const geo = readDomGeometry(el, node)
          if (isCardAlignedInViewport(geo, jump.align, 4)) {
            cancelActiveJump()
            return
          }
        }
        // Virtualization height changes during smooth scroll pushed the card
        // off-target; switch to convergent alignment to finish cleanly.
        activeJumpRef.current = {
          id: jump.id,
          align: jump.align,
          mode: 'converge',
          framesLeft: CONVERGE_MAX_FRAMES,
          settledFrames: 0,
        }
        scheduleStep()
        return
      }

      // mode === 'converge'
      const node = cardNodesRef.current.get(jump.id)
      if (!node || !el.contains(node)) {
        const est = computeEstimatedForIdx(el, idx, jump.id, jump.align)
        if (Math.abs(el.scrollTop - est) > CONVERGE_TOLERANCE_PX) {
          el.scrollTop = est
        }
        if (Math.abs(scrollTopRef.current - est) > CONVERGE_TOLERANCE_PX) {
          scrollTopRef.current = est
          setScrollTop(est)
        }
        jump.settledFrames = 0
        scheduleStep()
        return
      }

      const geo = readDomGeometry(el, node)
      // Always center/align precisely during convergence (even if barely clipped
      // at the edge after the rough estimated jump).
      const maxScroll = Math.max(0, geo.listScrollHeight - geo.listClientHeight)
      const cardTopInScroll = geo.listScrollTop + (geo.cardTop - geo.listTop)
      const rawTop =
        jump.align === 'start'
          ? cardTopInScroll - 2
          : cardTopInScroll - (geo.listClientHeight - geo.cardHeight) / 2
      const desiredTop = Math.max(0, Math.min(rawTop, maxScroll))

      if (Math.abs(el.scrollTop - desiredTop) > CONVERGE_TOLERANCE_PX) {
        el.scrollTop = desiredTop
        const actual = el.scrollTop
        if (Math.abs(scrollTopRef.current - actual) > CONVERGE_TOLERANCE_PX) {
          scrollTopRef.current = actual
          setScrollTop(actual)
        }
        jump.settledFrames = 0
        scheduleStep()
        return
      }

      jump.settledFrames++
      if (jump.settledFrames >= CONVERGE_SETTLE_FRAMES) {
        cancelActiveJump()
        return
      }
      scheduleStep()
    }

    scrollToCardRef.current = (
      id: string,
      behavior: ScrollBehavior = 'smooth',
      align: ScrollAlign = 'center',
    ) => {
      const el = cardListRef.current
      if (!el || el.clientHeight <= 0) return
      const idx = cardsRef.current.findIndex(c => c.source.id === id)
      if (idx === -1) return

      cancelActiveJump()

      const node = cardNodesRef.current.get(id)
      if (node && el.contains(node)) {
        const geo = readDomGeometry(el, node)
        const targetTop = computeDomScrollTarget(geo, align)
        if (targetTop === null) return
        el.scrollTo({ top: targetTop, behavior })
        if (shouldVirtualizeRef.current && behavior === 'smooth') {
          activeJumpRef.current = {
            id,
            align,
            mode: 'smooth-verify',
            lastScrollTop: el.scrollTop,
            idleFrames: 0,
            framesLeft: SMOOTH_VERIFY_MAX_FRAMES,
          }
          scheduleStep()
        }
        return
      }

      // Target card is virtualized out of the DOM: jump straight to the
      // estimated offset so it mounts immediately, then converge onto its real
      // DOM position once ResizeObserver measures the slice.
      const est = computeEstimatedForIdx(el, idx, id, align)
      el.scrollTop = est
      scrollTopRef.current = est
      setScrollTop(est)
      activeJumpRef.current = {
        id,
        align,
        mode: 'converge',
        framesLeft: CONVERGE_MAX_FRAMES,
        settledFrames: 0,
      }
      scheduleStep()
    }

    return () => {
      scrollToCardRef.current = null
      cancelActiveJump()
    }
  }, [cardListRef, scrollToCardRef, cancelActiveJump])

  // Always track mounted card DOM nodes; additionally observe heights when
  // virtualizing.
  const wrappedActions = useMemo<SourceCardActions>(() => {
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
          if (shouldVirtualizeRef.current) {
            cardResizeObserverRef.current?.observe(el)
          }
        }
      },
    }
  }, [cardActions])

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
      {cards.length === 0 && emptyState ? (
        emptyState
      ) : (
        <>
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
        </>
      )}
    </div>
  )
}
