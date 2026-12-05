// Pure inline-spacing heuristics shared by PDF text extraction and tests.
// Kept free of pdfjs/Vite worker imports so Node unit tests can import it directly.

// Text items within a line are joined with a single space unless their
// x-gap is smaller than this fraction of font height (glyphs abutting).
// Standard word spaces in Times New Roman / Calibri / Arial are ~0.20–0.28 em,
// so 0.18 preserves word boundaries (especially at regular->italic transitions)
// while still keeping sub-word kerning splits (<0.12 em) glued together.
export const INLINE_SPACE_GAP_RATIO = 0.18

const SENTENCE_PUNCT_END_RE = /[.,;:?!]$/
const LEADING_SPACE_OR_PUNCT_RE = /^[\s.,;:?!)\]]/

export interface InlineSpanEdge {
  text: string
  x0: number
  x1: number
  fontHeight: number
  fontName: string
}

export function shouldInsertInlineSpace(
  prev: Pick<InlineSpanEdge, 'text' | 'x1' | 'fontHeight' | 'fontName'>,
  item: Pick<InlineSpanEdge, 'text' | 'x0' | 'fontHeight' | 'fontName'>,
): boolean {
  const gap = item.x0 - prev.x1
  const avgHeight = (prev.fontHeight + item.fontHeight) / 2
  if (gap > avgHeight * INLINE_SPACE_GAP_RATIO) return true
  // Regular->italic font switches (e.g. "Title." -> "Journal") frequently emit
  // a narrow positive x-advance gap below a full space width.
  if (
    prev.fontName !== item.fontName &&
    gap > 0 &&
    SENTENCE_PUNCT_END_RE.test(prev.text) &&
    !LEADING_SPACE_OR_PUNCT_RE.test(item.text)
  ) {
    return true
  }
  return false
}
