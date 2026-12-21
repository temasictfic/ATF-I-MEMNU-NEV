export type ScrollAlign = 'center' | 'start'

export interface DomScrollGeometry {
  listTop: number
  listBottom: number
  listClientHeight: number
  listScrollHeight: number
  listScrollTop: number
  cardTop: number
  cardBottom: number
  cardHeight: number
}

/**
 * Compute the desired `scrollTop` to align a mounted card inside its scrollable
 * list container. Returns `null` when `align === 'center'` and the card is
 * already completely visible within the viewport.
 */
export function computeDomScrollTarget(
  geo: DomScrollGeometry,
  align: ScrollAlign,
): number | null {
  if (geo.listClientHeight <= 0) return null
  if (
    align === 'center' &&
    geo.cardTop >= geo.listTop &&
    geo.cardBottom <= geo.listBottom
  ) {
    return null
  }
  const maxScroll = Math.max(0, geo.listScrollHeight - geo.listClientHeight)
  const cardTopInScroll = geo.listScrollTop + (geo.cardTop - geo.listTop)
  const rawTop =
    align === 'start'
      ? cardTopInScroll - 2
      : cardTopInScroll - (geo.listClientHeight - geo.cardHeight) / 2
  return Math.max(0, Math.min(rawTop, maxScroll))
}

/**
 * Check whether a mounted card is currently aligned/visible within tolerance.
 */
export function isCardAlignedInViewport(
  geo: DomScrollGeometry,
  align: ScrollAlign,
  tolerancePx = 4,
): boolean {
  if (geo.listClientHeight <= 0) return true
  if (align === 'center') {
    return (
      geo.cardTop >= geo.listTop - tolerancePx &&
      geo.cardBottom <= geo.listBottom + tolerancePx
    )
  }
  const maxScroll = Math.max(0, geo.listScrollHeight - geo.listClientHeight)
  const desired = computeDomScrollTarget(geo, 'start')
  if (desired === null) return true
  if (geo.listScrollTop >= maxScroll - tolerancePx && desired >= maxScroll - tolerancePx) {
    return true
  }
  return Math.abs(geo.listScrollTop - desired) <= tolerancePx
}

/**
 * Compute an initial estimated `scrollTop` for a card that is currently
 * virtualized out of the DOM, accounting for the list's top padding.
 */
export function computeEstimatedScrollTarget(params: {
  itemOffset: number
  itemHeight: number
  listPaddingTop: number
  listClientHeight: number
  totalContentHeight: number
  align: ScrollAlign
}): number {
  const {
    itemOffset,
    itemHeight,
    listPaddingTop,
    listClientHeight,
    totalContentHeight,
    align,
  } = params
  const itemTop = listPaddingTop + itemOffset
  const rawTop =
    align === 'start'
      ? itemTop - 2
      : itemTop - (listClientHeight - itemHeight) / 2
  const maxEstimated = Math.max(0, totalContentHeight + listPaddingTop * 2 - listClientHeight)
  return Math.max(0, Math.min(rawTop, maxEstimated))
}
