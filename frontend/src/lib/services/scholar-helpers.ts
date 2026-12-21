/**
 * Pure helper utilities for Google Scholar scanning.
 * Kept free of DOM/store/network dependencies so Node unit tests can import them directly.
 */

export const APA_ENRICH_MIN_SCORE = 0.35

/**
 * Cheap token-overlap similarity used to pick the single best candidate
 * to enrich with APA. This is not the authoritative score — the backend
 * does proper scoring — but it's a good-enough ranker to decide which
 * cid (if any) is worth paying the extra Scholar request for.
 */
export function quickTitleScore(candTitle: string, refText: string): number {
  const norm = (s: string): string[] =>
    s
      .toLowerCase()
      .replace(/[^\p{L}\p{N}\s]/gu, ' ')
      .split(/\s+/)
      .filter(Boolean)
  const a = norm(candTitle)
  const b = norm(refText)
  if (!a.length || !b.length) return 0
  const refSet = new Set(b)
  let overlap = 0
  for (const tok of a) if (refSet.has(tok)) overlap++
  return overlap / Math.max(a.length, b.length)
}

/**
 * Decide whether the top Scholar candidate is relevant enough to justify
 * a follow-up APA "Cite" request (which costs 1.5–3s + an extra Scholar hit).
 */
export function shouldFetchApaForCandidate(
  cand: { title: string; scraped_truncated?: boolean; cid?: string } | undefined,
  searchText: string,
): boolean {
  if (!cand || !cand.scraped_truncated || !cand.cid) return false
  return quickTitleScore(cand.title, searchText) >= APA_ENRICH_MIN_SCORE
}

/**
 * Canonical session-cache key for a Scholar search query.
 */
export function normalizeScholarQueryKey(searchText: string): string {
  return searchText
    .slice(0, 300)
    .toLowerCase()
    .replace(/\s+/g, ' ')
    .trim()
}

/**
 * Extract the `q=` query string from a pre-built Google Scholar URL
 * (populated by the backend during API verification from NER-extracted title),
 * so queue construction can reuse it without a redundant `/extract-fields` call.
 */
export function extractQueryFromScholarUrl(scholarUrl: string | undefined | null): string {
  if (!scholarUrl) return ''
  try {
    const parsed = new URL(scholarUrl)
    return (parsed.searchParams.get('q') ?? '').trim()
  } catch {
    return ''
  }
}

/**
 * Extract a clean journal name from Scholar's `.gs_a` middle segment
 * (`Authors - Journal, 2023 - Publisher`) only when it is not truncated (`…`).
 */
export function parseScrapedScholarJournal(metaText: string): string {
  const parts = metaText.split(' - ')
  if (parts.length < 2) return ''
  const middle = (parts[1] || '').trim()
  if (!middle || middle.includes('\u2026')) return ''
  const withoutYear = middle.replace(/,?\s*\b(?:19|20)\d{2}\b\s*$/, '').trim()
  if (!withoutYear || /^\d+$/.test(withoutYear)) return ''
  return withoutYear
}

/**
 * Return true when `url` is hosted on Google Scholar (e.g. `scholar.google.com`
 * or regional equivalents like `scholar.google.com.tr`) and not a Google
 * `sorry` challenge host. Used to guard same-origin `/scholar?...` fetches and
 * CAPTCHA-resume probes.
 */
export function isScholarHostUrl(url: string | undefined | null): boolean {
  if (!url) return false
  try {
    const hostname = new URL(url).hostname.toLowerCase()
    if (hostname.includes('sorry.google.')) return false
    return /^scholar\.google\.[a-z]{2,3}(?:\.[a-z]{2})?$/.test(hostname)
  } catch {
    return false
  }
}
