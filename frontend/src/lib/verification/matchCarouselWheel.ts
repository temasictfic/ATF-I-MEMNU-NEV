export interface CarouselWheelState {
  accum: number
  lastTs: number
}

export interface CarouselWheelInput {
  deltaX: number
  deltaY: number
  deltaMode: number
  ctrlKey?: boolean
  now: number
}

export interface CarouselWheelStepResult {
  nextIndex: number
  preventDefault: boolean
  nextState: CarouselWheelState
}

/**
 * Pixel-equivalent delta required to advance one card.
 * Standard notched mouse wheels emit ~100–120 px per click (triggering
 * immediately on every notch), while high-precision trackpads accumulate
 * small micro-deltas smoothly without skipping multiple cards at once.
 */
export const WHEEL_STEP_THRESHOLD = 50
export const WHEEL_GESTURE_TIMEOUT_MS = 200

export function normalizeWheelDelta(
  deltaX: number,
  deltaY: number,
  deltaMode: number,
): { delta: number; isHorizontal: boolean } {
  const isHorizontal = Math.abs(deltaX) > Math.abs(deltaY)
  const raw = isHorizontal ? deltaX : deltaY
  const scale = deltaMode === 1 ? 40 : deltaMode === 2 ? 400 : 1
  return { delta: raw * scale, isHorizontal }
}

export function computeCarouselWheelStep(
  state: CarouselWheelState,
  input: CarouselWheelInput,
  activeIndex: number,
  count: number,
): CarouselWheelStepResult {
  if (count <= 1 || input.ctrlKey) {
    return {
      nextIndex: activeIndex,
      preventDefault: false,
      nextState: { accum: 0, lastTs: input.now },
    }
  }

  const { delta, isHorizontal } = normalizeWheelDelta(
    input.deltaX,
    input.deltaY,
    input.deltaMode,
  )

  if (delta === 0) {
    return {
      nextIndex: activeIndex,
      preventDefault: false,
      nextState: state,
    }
  }

  const dir = delta > 0 ? 1 : -1
  const canMove =
    (dir > 0 && activeIndex < count - 1) ||
    (dir < 0 && activeIndex > 0)

  if (!canMove) {
    return {
      nextIndex: activeIndex,
      preventDefault: isHorizontal,
      nextState: { accum: 0, lastTs: input.now },
    }
  }

  const timedOut = input.now - state.lastTs > WHEEL_GESTURE_TIMEOUT_MS
  const reversed = state.accum !== 0 && Math.sign(state.accum) !== dir
  const baseAccum = timedOut || reversed ? 0 : state.accum
  const nextAccum = baseAccum + delta

  if (Math.abs(nextAccum) >= WHEEL_STEP_THRESHOLD) {
    const nextIndex = Math.max(0, Math.min(count - 1, activeIndex + dir))
    return {
      nextIndex,
      preventDefault: true,
      nextState: { accum: 0, lastTs: input.now },
    }
  }

  return {
    nextIndex: activeIndex,
    preventDefault: true,
    nextState: { accum: nextAccum, lastTs: input.now },
  }
}
