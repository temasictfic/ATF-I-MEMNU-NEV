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
  computeCarouselWheelStep,
  normalizeWheelDelta,
  WHEEL_GESTURE_TIMEOUT_MS,
} = await import('../src/lib/verification/matchCarouselWheel.ts')

test('normalizeWheelDelta picks dominant axis and scales line/page delta modes', () => {
  assert.deepEqual(normalizeWheelDelta(0, 100, 0), { delta: 100, isHorizontal: false })
  assert.deepEqual(normalizeWheelDelta(-120, 10, 0), { delta: -120, isHorizontal: true })
  assert.deepEqual(normalizeWheelDelta(0, 3, 1), { delta: 120, isHorizontal: false })
  assert.deepEqual(normalizeWheelDelta(0, -1, 2), { delta: -400, isHorizontal: false })
})

test('standard mouse wheel notch advances and retreats one card at a time', () => {
  let state = { accum: 0, lastTs: 0 }

  // Wheel down -> next card (0 -> 1)
  let res = computeCarouselWheelStep(
    state,
    { deltaX: 0, deltaY: 100, deltaMode: 0, now: 1000 },
    0,
    3,
  )
  assert.equal(res.nextIndex, 1)
  assert.equal(res.preventDefault, true)
  state = res.nextState

  // Wheel down -> next card (1 -> 2)
  res = computeCarouselWheelStep(
    state,
    { deltaX: 0, deltaY: 100, deltaMode: 0, now: 1050 },
    1,
    3,
  )
  assert.equal(res.nextIndex, 2)
  assert.equal(res.preventDefault, true)
  state = res.nextState

  // Wheel up -> previous card (2 -> 1)
  res = computeCarouselWheelStep(
    state,
    { deltaX: 0, deltaY: -100, deltaMode: 0, now: 1100 },
    2,
    3,
  )
  assert.equal(res.nextIndex, 1)
  assert.equal(res.preventDefault, true)
})

test('trackpad micro-deltas accumulate until threshold and reset on direction change or timeout', () => {
  let state = { accum: 0, lastTs: 0 }

  // Small delta below threshold: prevent default (can move), stay on card 0
  let res = computeCarouselWheelStep(
    state,
    { deltaX: 20, deltaY: 0, deltaMode: 0, now: 1000 },
    0,
    3,
  )
  assert.equal(res.nextIndex, 0)
  assert.equal(res.preventDefault, true)
  assert.equal(res.nextState.accum, 20)
  state = res.nextState

  // Second small delta crosses threshold (20 + 35 = 55 >= 50) -> advances to 1
  res = computeCarouselWheelStep(
    state,
    { deltaX: 35, deltaY: 0, deltaMode: 0, now: 1020 },
    0,
    3,
  )
  assert.equal(res.nextIndex, 1)
  assert.equal(res.preventDefault, true)
  assert.equal(res.nextState.accum, 0)
  state = res.nextState

  // Partial delta followed by timeout resets stale accumulation
  res = computeCarouselWheelStep(
    state,
    { deltaX: 0, deltaY: 30, deltaMode: 0, now: 2000 },
    1,
    3,
  )
  assert.equal(res.nextIndex, 1)
  state = res.nextState

  res = computeCarouselWheelStep(
    state,
    { deltaX: 0, deltaY: 30, deltaMode: 0, now: 2000 + WHEEL_GESTURE_TIMEOUT_MS + 10 },
    1,
    3,
  )
  assert.equal(res.nextIndex, 1)
  assert.equal(res.nextState.accum, 30)
})

test('boundaries allow vertical scroll chaining while swallowing horizontal overscroll', () => {
  const init = { accum: 0, lastTs: 0 }

  // At first card, vertical wheel up lets sidebar scroll
  const vertStart = computeCarouselWheelStep(
    init,
    { deltaX: 0, deltaY: -100, deltaMode: 0, now: 1000 },
    0,
    3,
  )
  assert.equal(vertStart.nextIndex, 0)
  assert.equal(vertStart.preventDefault, false)

  // At last card, vertical wheel down lets sidebar scroll
  const vertEnd = computeCarouselWheelStep(
    init,
    { deltaX: 0, deltaY: 100, deltaMode: 0, now: 1000 },
    2,
    3,
  )
  assert.equal(vertEnd.nextIndex, 2)
  assert.equal(vertEnd.preventDefault, false)

  // At last card, horizontal scroll right still prevents default
  const horizEnd = computeCarouselWheelStep(
    init,
    { deltaX: 100, deltaY: 0, deltaMode: 0, now: 1000 },
    2,
    3,
  )
  assert.equal(horizEnd.nextIndex, 2)
  assert.equal(horizEnd.preventDefault, true)
})

test('ignores single-item carousels and ctrl+wheel zoom gestures', () => {
  const init = { accum: 0, lastTs: 0 }

  const single = computeCarouselWheelStep(
    init,
    { deltaX: 0, deltaY: 100, deltaMode: 0, now: 1000 },
    0,
    1,
  )
  assert.equal(single.nextIndex, 0)
  assert.equal(single.preventDefault, false)

  const zoom = computeCarouselWheelStep(
    init,
    { deltaX: 0, deltaY: 100, deltaMode: 0, ctrlKey: true, now: 1000 },
    0,
    3,
  )
  assert.equal(zoom.nextIndex, 0)
  assert.equal(zoom.preventDefault, false)
})
