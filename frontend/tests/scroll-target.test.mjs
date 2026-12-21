import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { test } from 'node:test'

registerHooks({
  resolve(specifier, context, nextResolve) {
    try {
      return nextResolve(specifier, context)
    } catch (err) {
      if (specifier.startsWith('.') && !specifier.endsWith('.ts')) {
        return nextResolve(`${specifier}.ts`, context)
      }
      throw err
    }
  },
})

const {
  computeDomScrollTarget,
  computeEstimatedScrollTarget,
  isCardAlignedInViewport,
} = await import('../src/lib/verification/scrollTarget.ts')

test('computeDomScrollTarget returns null when card is already fully visible in center mode', () => {
  const target = computeDomScrollTarget({
    listTop: 100,
    listBottom: 800,
    listClientHeight: 700,
    listScrollHeight: 4000,
    listScrollTop: 500,
    cardTop: 220,
    cardBottom: 320,
    cardHeight: 100,
  }, 'center')
  assert.equal(target, null)
})

test('computeDomScrollTarget centers off-screen card and clamps within scroll bounds', () => {
  const centered = computeDomScrollTarget({
    listTop: 100,
    listBottom: 800,
    listClientHeight: 700,
    listScrollHeight: 6000,
    listScrollTop: 0,
    cardTop: 2100, // 2000px below listTop
    cardBottom: 2200,
    cardHeight: 100,
  }, 'center')
  assert.equal(centered, 2000 - (700 - 100) / 2)

  // Near top clamps to 0
  const nearTop = computeDomScrollTarget({
    listTop: 100,
    listBottom: 800,
    listClientHeight: 700,
    listScrollHeight: 6000,
    listScrollTop: 1000,
    cardTop: -850, // cardTopInScroll = 50
    cardBottom: -750,
    cardHeight: 100,
  }, 'center')
  assert.equal(nearTop, 0)

  // Near bottom clamps to maxScroll
  const nearBottom = computeDomScrollTarget({
    listTop: 100,
    listBottom: 800,
    listClientHeight: 700,
    listScrollHeight: 2000,
    listScrollTop: 0,
    cardTop: 1980, // cardTopInScroll = 1880
    cardBottom: 2080,
    cardHeight: 100,
  }, 'center')
  assert.equal(nearBottom, 1300)
})

test('computeDomScrollTarget aligns card to top edge in start mode even when already visible', () => {
  const startTop = computeDomScrollTarget({
    listTop: 100,
    listBottom: 800,
    listClientHeight: 700,
    listScrollHeight: 4000,
    listScrollTop: 500,
    cardTop: 350, // cardTopInScroll = 750
    cardBottom: 450,
    cardHeight: 100,
  }, 'start')
  assert.equal(startTop, 748)
})

test('isCardAlignedInViewport checks center visibility and start alignment within tolerance', () => {
  assert.equal(isCardAlignedInViewport({
    listTop: 100,
    listBottom: 800,
    listClientHeight: 700,
    listScrollHeight: 4000,
    listScrollTop: 500,
    cardTop: 98,
    cardBottom: 200,
    cardHeight: 102,
  }, 'center', 4), true)

  assert.equal(isCardAlignedInViewport({
    listTop: 100,
    listBottom: 800,
    listClientHeight: 700,
    listScrollHeight: 4000,
    listScrollTop: 500,
    cardTop: 80,
    cardBottom: 180,
    cardHeight: 100,
  }, 'center', 4), false)

  assert.equal(isCardAlignedInViewport({
    listTop: 100,
    listBottom: 800,
    listClientHeight: 700,
    listScrollHeight: 4000,
    listScrollTop: 748,
    cardTop: 102,
    cardBottom: 202,
    cardHeight: 100,
  }, 'start', 4), true)
})

test('computeEstimatedScrollTarget includes top padding and converges in a simulated virtualized list', () => {
  // Simulate 100 cards whose real heights (97px..145px) differ substantially
  // from DEFAULT_CARD_HEIGHT (112px). Verify jumping to an unmounted card
  // mounts it immediately and converges to exact center within a few steps.
  const DEFAULT_H = 112
  const GAP = 8
  const PAD_TOP = 12
  const VIEWPORT_H = 700
  const OVERSCAN = 600
  const realHeights = Array.from({ length: 100 }, (_, i) => (i % 5 === 0 ? 145 : 97))
  const measured = new Map()

  function buildOffsets() {
    const offsets = new Float64Array(realHeights.length)
    let y = 0
    for (let i = 0; i < realHeights.length; i++) {
      offsets[i] = y
      const h = measured.get(i) ?? DEFAULT_H
      y += h + (i < realHeights.length - 1 ? GAP : 0)
    }
    return { offsets, totalHeight: y }
  }

  function visibleRange(scrollTop, offsets) {
    const minY = Math.max(0, scrollTop - OVERSCAN)
    const maxY = scrollTop + VIEWPORT_H + OVERSCAN
    let start = 0
    while (start < realHeights.length - 1 && offsets[start] + (measured.get(start) ?? DEFAULT_H) < minY) {
      start++
    }
    let end = start
    while (end < realHeights.length - 1 && offsets[end] < maxY) {
      end++
    }
    return { start, end }
  }

  const targetIdx = 64
  let layout = buildOffsets()
  let scrollTop = computeEstimatedScrollTarget({
    itemOffset: layout.offsets[targetIdx],
    itemHeight: measured.get(targetIdx) ?? DEFAULT_H,
    listPaddingTop: PAD_TOP,
    listClientHeight: VIEWPORT_H,
    totalContentHeight: layout.totalHeight,
    align: 'center',
  })

  // Render slice at estimated scrollTop: targetIdx MUST mount on first pass
  let range = visibleRange(scrollTop, layout.offsets)
  assert.ok(targetIdx >= range.start && targetIdx <= range.end, 'target card mounts immediately')

  // Converge as ResizeObserver measures the mounted slice
  for (let step = 0; step < 10; step++) {
    for (let i = range.start; i <= range.end; i++) {
      measured.set(i, realHeights[i])
    }
    layout = buildOffsets()
    const cardTopInScroll = PAD_TOP + layout.offsets[targetIdx]
    const cardHeight = realHeights[targetIdx]
    const maxScroll = Math.max(0, layout.totalHeight + PAD_TOP * 2 - VIEWPORT_H)
    const desired = Math.max(0, Math.min(cardTopInScroll - (VIEWPORT_H - cardHeight) / 2, maxScroll))
    if (Math.abs(scrollTop - desired) <= 2) break
    scrollTop = desired
    range = visibleRange(scrollTop, layout.offsets)
  }

  // Final verification: target card is mounted and centered within 2px
  range = visibleRange(scrollTop, layout.offsets)
  assert.ok(targetIdx >= range.start && targetIdx <= range.end)
  const finalCardTop = PAD_TOP + layout.offsets[targetIdx] - scrollTop
  const expectedCenterTop = (VIEWPORT_H - realHeights[targetIdx]) / 2
  assert.ok(
    Math.abs(finalCardTop - expectedCenterTop) <= 2,
    `expected card near ${expectedCenterTop}px, got ${finalCardTop}px`,
  )
})
