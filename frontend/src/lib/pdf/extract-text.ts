// Client-side replacement for the backend's `/api/parse/extract-text` endpoint.
// Given a loaded pdfjs-dist document and a bbox in pixel (SCALE) coordinates,
// returns the concatenated text of items whose rendered rect intersects the
// bbox, joined in reading order.

import type { PDFDocumentProxy, TextItem } from 'pdfjs-dist/types/src/display/api'
import { getPdfjs } from './pdfjs-setup'
import { SCALE } from './types'

interface PixelBbox {
  x0: number
  y0: number
  x1: number
  y1: number
}

export async function extractTextInBbox(
  doc: PDFDocumentProxy,
  pageIndex: number, // 0-indexed, matching SourceRectangle.bbox.page
  bbox: PixelBbox
): Promise<string> {
  const page = await doc.getPage(pageIndex + 1)
  try {
    const viewport = page.getViewport({ scale: SCALE })
    const textContent = await page.getTextContent()
    const pdfjsLib = await getPdfjs()

    interface Hit {
      text: string
      y: number
      x: number
    }
    const hits: Hit[] = []

    for (const raw of textContent.items) {
      if (!('str' in raw)) continue
      const item = raw as TextItem
      if (!item.str) continue

      // Transform the item's text matrix into viewport (pixel) coordinates.
      // Same math as parser.ts.
      const tx = pdfjsLib.Util.transform(viewport.transform, item.transform as number[])
      const fontHeight = Math.hypot(tx[2], tx[3])
      if (fontHeight === 0) continue

      const baselineX = tx[4]
      const baselineY = tx[5]
      const widthPx = item.width * SCALE
      const itemX0 = baselineX
      const itemY0 = baselineY - fontHeight
      const itemX1 = baselineX + widthPx
      const itemY1 = baselineY

      // Normalize inverted drag rects and intersect with a small tolerance.
      const bx0 = Math.min(bbox.x0, bbox.x1)
      const bx1 = Math.max(bbox.x0, bbox.x1)
      const by0 = Math.min(bbox.y0, bbox.y1)
      const by1 = Math.max(bbox.y0, bbox.y1)
      const tol = 2
      const intersects =
        itemX1 > bx0 - tol &&
        itemX0 < bx1 + tol &&
        itemY1 > by0 - tol &&
        itemY0 < by1 + tol
      if (!intersects) continue

      hits.push({
        text: item.str,
        y: itemY1, // baseline — stable for line grouping
        x: itemX0,
      })
    }

    // Strict weak ordering: sort strictly by y, cluster into lines within 3px,
    // then sort each line strictly by x so TimSort never sees a non-transitive comparator.
    hits.sort((a, b) => (a.y - b.y) || (a.x - b.x))
    const lines: Array<typeof hits> = []
    for (const h of hits) {
      const last = lines[lines.length - 1]
      if (last && Math.abs(h.y - last[0].y) <= 3) {
        last.push(h)
      } else {
        lines.push([h])
      }
    }
    const ordered = lines.flatMap(line => line.sort((a, b) => a.x - b.x))

    // Re-join with spaces, collapsing doubles.
    return ordered
      .map(h => h.text)
      .join(' ')
      .replace(/\s+/g, ' ')
      .trim()
  } finally {
    page.cleanup()
  }
}
