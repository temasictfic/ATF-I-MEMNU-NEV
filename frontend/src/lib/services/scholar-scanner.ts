/**
 * Google Scholar automated scanner.
 *
 * Uses a hidden <atfi-webview> (native WebView2) to sequentially search Google Scholar
 * for non-High sources, extract results from the DOM, and send them
 * to the backend for scoring.
 */

import type { DecisionTag, ScholarCandidate } from '../api/types'
import { api } from '../api/rest-client'
import {
  isScholarHostUrl,
  normalizeScholarQueryKey,
  quickTitleScore,
  shouldFetchApaForCandidate,
} from './scholar-helpers'

// --- Types ---

export interface ScholarQueueItem {
  pdfId: string
  sourceId: string
  searchText: string
  fullSourceText: string
}

export type ScholarScanStatus = 'idle' | 'scanning' | 'captcha' | 'done' | 'cancelled'

export type ScholarScanPhase =
  | 'idle'
  | 'preparing'
  | 'pacing'
  | 'cooldown'
  | 'loading'
  | 'fetching_apa'
  | 'scoring'
  | 'captcha'

export interface ScholarSourceDoneEvent {
  pdfId: string
  sourceId: string
  updated: boolean
  bestMatchChanged: boolean
  candidatesCount: number
  decisionTag: DecisionTag | null
  previousDecisionTag: DecisionTag | null
  fromCache: boolean
  skipped: boolean
}

export interface ScholarScanCallbacks {
  onStatusChange: (status: ScholarScanStatus) => void
  onPhaseChange?: (phase: ScholarScanPhase, sourceId: string | null) => void
  onProgress: (current: number, total: number, foundCount: number) => void
  onCaptcha: (url: string) => void
  onCaptchaResolved: () => void  // close overlay + cleanup after CAPTCHA
  onError: (sourceId: string, error: string) => void
  onSourceDone: (event: ScholarSourceDoneEvent) => void
  /** Called right before hitting Scholar so sources that became Valid or Muaf
   *  while waiting in queue can early-exit with zero Scholar requests. */
  shouldSkipItem?: (item: ScholarQueueItem) => boolean
}

// --- Shared in-page detection fragments ---
// These JS source strings are injected into the webview as part of larger
// scripts. Keeping them in one place means the renderer's resume probes and
// the scanner's extraction loop use the *same* CAPTCHA/result definitions —
// previously they had drifted, with the renderer missing localized markers
// (e.g. Turkish "alışılmadık trafik") that the scanner already detected.
const CAPTCHA_DETECTION_FN_JS = `
function detectCaptcha() {
  var CAPTCHA_SELECTORS = '#gs_captcha_f, #gs_captcha_ccl, #captcha-form, #recaptcha, iframe[src*="recaptcha"], iframe[src*="captcha"]';
  if (document.querySelector(CAPTCHA_SELECTORS)) return true;
  if (window.location.hostname.indexOf('sorry.google.com') !== -1) return true;
  var title = (document.title || '').toLowerCase();
  if (title.indexOf('sorry') !== -1 || title.indexOf('unusual traffic') !== -1) return true;
  if (title.indexOf('\\u00fczg\\u00fcn\\u00fcz') !== -1) return true; // "Üzgünüz"
  var bodyText = (document.body && document.body.innerText) || '';
  if (bodyText.indexOf('unusual traffic') !== -1 || bodyText.indexOf('not a robot') !== -1) return true;
  if (bodyText.indexOf('al\\u0131\\u015f\\u0131lmad\\u0131k trafik') !== -1) return true; // "alışılmadık trafik"
  if (bodyText.indexOf('robot olmad\\u0131\\u011f\\u0131n\\u0131z') !== -1) return true; // "robot olmadığınız"
  return false;
}
`

const RESULT_DETECTION_FN_JS = `
var RESULT_SELECTORS = ['.gs_r.gs_or.gs_scl', '.gs_r.gs_or', '.gs_ri', '[data-cid]'];
function findItems() {
  for (var i = 0; i < RESULT_SELECTORS.length; i++) {
    var items = document.querySelectorAll(RESULT_SELECTORS[i]);
    if (items.length) return items;
  }
  return [];
}
function hasResultsContainer() {
  return !!document.querySelector('#gs_res_ccl, #gs_res_ccl_mid, .gs_r, .gs_ri');
}
`

const EXTRACT_ITEMS_FN_JS = `
  function extract(items) {
    var results = [];
    for (var i = 0; i < items.length; i++) {
      var el = items[i];
      // Prefer the anchor (has href for URL extraction). Fall back to the
      // .gs_rt heading itself for [ALINTI]/[CITATION]-only entries that
      // Scholar lists without a clickable link (no DOI, no PDF, just a
      // cluster record). Skipping these lost correct matches for papers
      // indexed only via Scholar's citation graph.
      var titleEl = el.querySelector('.gs_rt a')
        || el.querySelector('h3 a')
        || el.querySelector('a[data-clk]')
        || el.querySelector('.gs_rt')
        || el.querySelector('h3');
      if (!titleEl) continue;
      // Drop the .gs_ctu type markers ("[ALINTI]", "[C]", "[PDF]", "[BOOK]",
      // etc.) before reading text — they live in a child span inside .gs_rt.
      var titleText = '';
      if (titleEl.cloneNode) {
        var clone = titleEl.cloneNode(true);
        var markers = clone.querySelectorAll('.gs_ctu, .gs_ct1, .gs_ct2');
        for (var mk = 0; mk < markers.length; mk++) {
          markers[mk].parentNode && markers[mk].parentNode.removeChild(markers[mk]);
        }
        titleText = clone.textContent || '';
      } else {
        titleText = titleEl.textContent || '';
      }
      // Also strip any leading "[...]" prefixes left over (multiple possible).
      var title = titleText.replace(/^\\s*(?:\\[[^\\]]*\\]\\s*)+/, '').trim();
      if (!title) continue;
      var url = titleEl.href || '';
      var metaEl = el.querySelector('.gs_a');
      var metaText = metaEl ? (metaEl.textContent || '') : '';
      var parts = metaText.split(' - ');
      var authorsPart = (parts[0] || '').trim();
      var authors = authorsPart.split(',').map(function(a) { return a.trim(); })
        .filter(function(a) { return a.length > 0 && a !== '\\u2026'; });
      var journal = '';
      if (parts.length >= 2) {
        var middlePart = (parts[1] || '').trim();
        if (middlePart && middlePart.indexOf('\\u2026') === -1) {
          var cleanedVenue = middlePart.replace(/,?\\s*\\b(?:19|20)\\d{2}\\b\\s*$/, '').trim();
          if (cleanedVenue && !/^\\d+$/.test(cleanedVenue)) {
            journal = cleanedVenue;
          }
        }
      }
      var year = null;
      var yearMatch = metaText.match(/\\b(19|20)\\d{2}\\b/);
      if (yearMatch) year = parseInt(yearMatch[0]);
      var doi = null;
      var links = el.querySelectorAll('a');
      for (var j = 0; j < links.length; j++) {
        var href = links[j].href || '';
        var doiMatch = href.match(/doi\\.org\\/(10\\.\\d{4,}\\/.+?)(?:[?&#]|$)/);
        if (doiMatch) { doi = decodeURIComponent(doiMatch[1]); break; }
      }
      var snippetEl = el.querySelector('.gs_rs');
      var snippet = snippetEl ? (snippetEl.textContent || '').trim() : '';
      // "…" (U+2026) in any scraped field signals Scholar truncation —
      // title can be cut, .gs_a authors/journal line often is. TS-side
      // uses this to decide whether to fetch APA for this one candidate.
      var scrapedTruncated =
        title.indexOf('\\u2026') !== -1 ||
        metaText.indexOf('\\u2026') !== -1;
      var cidEl = el.closest ? (el.closest('[data-cid]') || el) : el;
      var cid = (cidEl && cidEl.getAttribute) ? (cidEl.getAttribute('data-cid') || '') : '';
      results.push({
        title: title, authors: authors, year: year, doi: doi, journal: journal,
        url: url, snippet: snippet, apa_citation: '',
        scraped_truncated: scrapedTruncated, cid: cid
      });
    }
    return results;
  }
`

export interface ScholarPageProbeResult {
  url: string
  hasCaptcha: boolean
  hasResults: boolean
  ready: string
  results: ScholarCandidate[] | null
}

// Lightweight one-shot probe used by the renderer to decide whether the
// overlay is on a real Scholar results page (CAPTCHA solved) or still
// showing the challenge. Also extracts results in the same pass so
// resumeAfterCaptcha() can close the overlay immediately without a second
// executeJavaScript round-trip. Returns immediately — no polling.
export const PROBE_PAGE_STATE_SCRIPT = `
(function() {
  ${CAPTCHA_DETECTION_FN_JS}
  ${RESULT_DETECTION_FN_JS}
  ${EXTRACT_ITEMS_FN_JS}
  var hasCaptcha = detectCaptcha();
  var ready = document.readyState;
  var readyDom = ready === 'complete' || ready === 'interactive';
  var hasResults = hasResultsContainer();
  var results = null;
  if (!hasCaptcha && readyDom && hasResults) {
    var items = findItems();
    if (items.length > 0) {
      results = extract(items);
    } else {
      var mid = document.querySelector('#gs_res_ccl_mid');
      if (mid && (mid.textContent || '').trim().length > 0) {
        results = [];
      }
    }
  }
  return {
    url: window.location.href,
    hasCaptcha: hasCaptcha,
    hasResults: hasResults,
    ready: ready,
    results: results
  };
})()
`

// --- Extraction script injected into the webview ---
// Single async IIFE that polls up to 2500ms for either CAPTCHA markers or
// result items, extracts in the same pass, and short-circuits as soon as
// either is found. This replaces the old pair of separate DETECT+EXTRACT
// scripts and the hardcoded 2500ms post-load sleep — pages that render in
// 200-500ms (most of them) now complete extraction in well under a second
// instead of waiting out the full delay.
const POLL_AND_EXTRACT_SCRIPT = `
(async function() {
  ${CAPTCHA_DETECTION_FN_JS}
  ${RESULT_DETECTION_FN_JS}
  ${EXTRACT_ITEMS_FN_JS}

  // Confirmed empty-results page: Scholar finished parsing #gs_res_ccl_mid
  // with its "did not match any articles" message and zero result cards.
  // Scholar results are server-rendered HTML, so 'interactive' (DOM parsed)
  // is sufficient here without waiting on slow subresources for 'complete'.
  function isConfirmedEmptyResults() {
    if (document.readyState !== 'complete' && document.readyState !== 'interactive') return false;
    var mid = document.querySelector('#gs_res_ccl_mid');
    if (!mid) return false;
    if (findItems().length > 0) return false;
    return ((mid.textContent || '').trim().length > 0);
  }

  // Poll at 100ms intervals up to 2500ms. CAPTCHA check runs every tick so
  // we short-circuit immediately instead of waiting out the rest of the
  // deadline on a page that will never render results. Genuine 0-result pages
  // also fast-exit after one brief confirmation tick (~150ms) instead of
  // burning the full 2.5s timeout on every fabricated citation.
  var DEADLINE = Date.now() + 2500;
  var emptySeenAt = 0;
  while (Date.now() < DEADLINE) {
    if (detectCaptcha()) return { captcha: true, results: [] };
    var items = findItems();
    if (items.length > 0) return { captcha: false, results: extract(items) };
    if (isConfirmedEmptyResults()) {
      if (!emptySeenAt) {
        emptySeenAt = Date.now();
      } else if (Date.now() - emptySeenAt >= 150) {
        return { captcha: false, results: [] };
      }
    } else {
      emptySeenAt = 0;
    }
    await new Promise(function(r) { setTimeout(r, 100); });
  }
  // Timed out. Re-check CAPTCHA once more (some Scholar variants render
  // the CAPTCHA iframe after a delay) and otherwise return empty results.
  return { captcha: detectCaptcha(), results: [] };
})()
`

// --- Rate limiter ---

// One instance lives for the whole app session (the scanner is a singleton)
// and is deliberately never reset between scans: "Verify All" starting the
// next PDF's scan, or several single-card verifies in a row, must keep the
// same spacing from the previous Scholar request and the same post-CAPTCHA
// slowdown. Resetting per scan used to send those first searches in a burst.
const CAPTCHA_PENALTY_DECAY_MS = 30 * 60 * 1000

class ScholarRateLimiter {
  private baseDelay = 4000
  private lastRequest = 0
  private captchaCount = 0
  private lastCaptchaAt = 0
  private requestsSinceCaptcha = Infinity

  async waitForSlot(): Promise<void> {
    if (this.captchaCount > 0 && Date.now() - this.lastCaptchaAt > CAPTCHA_PENALTY_DECAY_MS) {
      this.captchaCount = 0
    }
    const jitter = Math.random() * 3000
    let delay = this.baseDelay + jitter

    if (this.requestsSinceCaptcha < 5) {
      delay = 8000 + Math.random() * 4000
    }
    if (this.captchaCount >= 2) {
      delay = Math.max(delay, 10000 + Math.random() * 5000)
    }

    const elapsed = Date.now() - this.lastRequest
    if (elapsed < delay) {
      await sleep(delay - elapsed)
    }
    this.markRequest()
  }

  // Shorter gap for a follow-up request tied to the page just loaded (the
  // APA "Cite" fetch): 1.5–3 s after the previous request, like a reader
  // clicking "Cite", instead of firing within a second of the page load.
  async waitForFollowUp(): Promise<void> {
    const delay = 1500 + Math.random() * 1500
    const elapsed = Date.now() - this.lastRequest
    if (elapsed < delay) {
      await sleep(delay - elapsed)
    }
    this.markRequest()
  }

  isInCaptchaCooldown(): boolean {
    if (this.captchaCount > 0 && Date.now() - this.lastCaptchaAt > CAPTCHA_PENALTY_DECAY_MS) {
      this.captchaCount = 0
    }
    return this.requestsSinceCaptcha < 5 || this.captchaCount >= 2
  }

  // Record a Scholar request that did not go through waitForSlot(), so the
  // next search is spaced from it.
  markRequest(): void {
    this.lastRequest = Date.now()
    this.requestsSinceCaptcha++
  }

  onCaptcha(): void {
    this.captchaCount++
    this.lastCaptchaAt = Date.now()
    this.requestsSinceCaptcha = 0
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

// `lookup=0` forces the full results page; without it Scholar may show a
// single "best result" view that breaks our scrape. Truncated to 300 chars
// because Scholar silently rejects very long queries.
export function buildSearchUrl(searchText: string): string {
  const query = encodeURIComponent(searchText.slice(0, 300))
  return `https://scholar.google.com/scholar?lookup=0&q=${query}`
}

// Standalone script that fetches the APA citation for a single cid via
// Scholar's "Cite" dialog. Runs as a same-origin fetch inside the webview
// so cookies attach automatically. Returns '' on CAPTCHA / parse failure;
// callers always fall back to the scraped fields in that case.
function buildFetchApaScript(cid: string): string {
  const safeCid = cid.replace(/[^A-Za-z0-9_-]/g, '')
  return `
(async function() {
  try {
    var citeUrl = '/scholar?q=info:' + ${JSON.stringify(safeCid)} + ':scholar.google.com/&output=cite&hl=en';
    var resp = await fetch(citeUrl, { credentials: 'same-origin' });
    if (!resp.ok) return '';
    var html = await resp.text();
    var lower = html.toLowerCase();
    if (lower.indexOf('unusual traffic') !== -1 || lower.indexOf('captcha') !== -1) return '';
    var doc = new DOMParser().parseFromString(html, 'text/html');
    var labels = doc.querySelectorAll('th, .gs_cith, dt');
    for (var i = 0; i < labels.length; i++) {
      var txt = (labels[i].textContent || '').trim();
      if (txt !== 'APA') continue;
      var tr = labels[i].closest && labels[i].closest('tr');
      if (tr) {
        var td = tr.querySelector('td');
        var cell = td ? (td.textContent || '').trim() : '';
        if (cell.length > 20) return cell;
      }
      var sib = labels[i].nextElementSibling;
      if (sib) {
        var sibText = (sib.textContent || '').trim();
        if (sibText.length > 20) return sibText;
      }
    }
    var rows = doc.querySelectorAll('.gs_citr');
    if (rows.length >= 2) {
      var apa = (rows[1].textContent || '').trim();
      if (apa.length > 20) return apa;
    }
    return '';
  } catch (e) {
    return '';
  }
})()`
}

// --- Scanner ---

const MAX_QUERY_CACHE_SIZE = 500

export class ScholarScanner {
  private webview: any = null
  private overlayWebview: any = null
  private queue: ScholarQueueItem[] = []
  private currentIndex = 0
  private foundCount = 0
  private status: ScholarScanStatus = 'idle'
  private phase: ScholarScanPhase = 'idle'
  private callbacks: ScholarScanCallbacks | null = null
  private rateLimiter = new ScholarRateLimiter()
  private cancelRequested = false
  // Bumped on every loadAndExtract call. The load closure captures its own
  // generation and checks after each await — if the counter has moved
  // forward, a newer call (or a cancellation) owns the webview now, so the
  // stale closure must not execute JS against it or resolve/reject.
  private loadGeneration = 0
  // Bumped by startScan() and cancel(). Each processNext() loop captures it
  // and exits as soon as it changes. Without this, a cancelled loop still
  // sleeping in waitForSlot() woke up after a restart (startScan resets
  // cancelRequested) and processed the *new* queue alongside the new loop.
  private scanGeneration = 0
  private abortActiveLoad: (() => void) | null = null
  private resumingCaptcha = false
  // Session-level cache mapping normalized query -> raw Scholar candidates
  // (including APA enrichment if fetched). Avoids duplicate Scholar requests
  // when multiple PDFs or cards cite the same work.
  private queryCache = new Map<string, ScholarCandidate[]>()

  setWebview(webview: any): void {
    this.webview = webview
    console.log(`[Scholar] Webview ${webview ? 'connected' : 'disconnected'}`)
  }

  setOverlayWebview(webview: any): void {
    this.overlayWebview = webview
  }

  setCallbacks(callbacks: ScholarScanCallbacks): void {
    this.callbacks = callbacks
  }

  getStatus(): ScholarScanStatus {
    return this.status
  }

  getPhase(): ScholarScanPhase {
    return this.phase
  }

  clearCache(): void {
    this.queryCache.clear()
  }

  private getCachedCandidates(searchText: string): ScholarCandidate[] | null {
    const key = normalizeScholarQueryKey(searchText)
    if (!key) return null
    const cached = this.queryCache.get(key)
    if (!cached) return null
    return cached.map((c) => ({ ...c, authors: [...c.authors] }))
  }

  private putCachedCandidates(searchText: string, candidates: ScholarCandidate[]): void {
    const key = normalizeScholarQueryKey(searchText)
    if (!key) return
    if (this.queryCache.size >= MAX_QUERY_CACHE_SIZE && !this.queryCache.has(key)) {
      const oldest = this.queryCache.keys().next().value
      if (oldest !== undefined) this.queryCache.delete(oldest)
    }
    this.queryCache.set(
      key,
      candidates.map((c) => ({ ...c, authors: [...c.authors] })),
    )
  }

  async startScan(queue: ScholarQueueItem[]): Promise<void> {
    if (this.status === 'scanning') return
    this.queue = queue
    this.currentIndex = 0
    this.foundCount = 0
    this.cancelRequested = false
    this.resumingCaptcha = false
    const gen = ++this.scanGeneration
    this.setStatus('scanning')
    this.callbacks?.onProgress(0, queue.length, 0)
    await this.processNext(gen)
  }

  cancel(): void {
    this.cancelRequested = true
    this.resumingCaptcha = false
    this.scanGeneration++
    // Bump the generation and tear down any active loadAndExtract listeners/timer
    // immediately so a restarted scan never gets duplicate script injections.
    this.loadGeneration++
    this.abortActiveLoad?.()
    this.abortActiveLoad = null
    this.setPhase('idle', null)
    this.setStatus('cancelled')
  }

  /** Abort only the currently active scan without emitting 'cancelled',
   *  allowing the store to immediately move to the next queued scan. */
  skipCurrent(): void {
    this.cancelRequested = true
    this.resumingCaptcha = false
    this.scanGeneration++
    this.loadGeneration++
    this.abortActiveLoad?.()
    this.abortActiveLoad = null
    this.status = 'idle'
    this.setPhase('idle', null)
  }

  async resumeAfterCaptcha(preExtractedCandidates?: ScholarCandidate[]): Promise<void> {
    console.log(`[Scholar] resumeAfterCaptcha called (status=${this.status})`)
    if (this.status !== 'captcha' || this.resumingCaptcha) {
      console.warn('[Scholar] Ignoring resume — not in captcha state or already resuming')
      return
    }

    const item = this.queue[this.currentIndex]
    if (!item) {
      console.warn('[Scholar] No current item, marking done')
      this.setPhase('idle', null)
      this.setStatus('done')
      return
    }

    // Prevent re-entry without flipping status to 'scanning' yet: changing
    // status away from 'captcha' lets VerificationPage auto-close the overlay
    // when no card is selected, which detaches the webview before we can
    // extract results from it.
    this.resumingCaptcha = true
    const gen = this.scanGeneration
    const superseded = (): boolean => this.cancelRequested || gen !== this.scanGeneration

    // Use candidates already extracted during the renderer's PROBE_PAGE_STATE_SCRIPT
    // pass when available so we avoid a redundant DevTools round-trip and close the
    // overlay immediately. Otherwise fall back to polling the overlay webview.
    // `null` means "extraction unavailable" (overlay missing/closed/threw/wrong
    // shape) and triggers the hidden-webview fallback below. An empty array
    // means "extraction succeeded, Scholar returned 0 hits" — a legitimate
    // signal we MUST NOT retry, otherwise we burn an extra request per
    // genuine no-result source.
    let candidates: ScholarCandidate[] | null = Array.isArray(preExtractedCandidates)
      ? preExtractedCandidates
      : null
    try {
      if (candidates === null) {
        const overlay = this.overlayWebview
        const overlayAttached = !!overlay && overlay.isConnected !== false
        console.log(`[Scholar] Overlay webview available: ${overlayAttached}`)
        if (overlayAttached) {
          try {
            if (overlay.isConnected !== false) {
              const extraction = await executeWithTimeout<any>(overlay, POLL_AND_EXTRACT_SCRIPT, 10_000)
              if (superseded()) return
              console.log('[Scholar] Overlay extraction:', JSON.stringify(extraction).substring(0, 300))
              if (extraction?.captcha) {
                // Overlay is still on a CAPTCHA page — stay in captcha state without
                // closing the overlay or advancing past this source.
                this.rateLimiter.onCaptcha()
                this.setPhase('captcha', item.sourceId)
                this.setStatus('captcha')
                this.callbacks?.onCaptcha(buildSearchUrl(item.searchText))
                return
              }
              if (extraction && Array.isArray(extraction.results)) {
                candidates = extraction.results
              }
            }
          } catch (err) {
            console.warn('[Scholar] Overlay extraction failed (overlay may be closed):', err)
          }
        }
      }

      if (superseded()) return
      this.setStatus('scanning')
    } finally {
      this.resumingCaptcha = false
    }

    // Always close the overlay (no-op if already closed)
    try {
      this.callbacks?.onCaptchaResolved()
    } catch (err) {
      console.warn('[Scholar] onCaptchaResolved failed:', err)
    }

    if (superseded()) return

    // Fallback: overlay extraction was unavailable, so retry the search via
    // the hidden webview. Cookies for the scholar partition are now valid
    // post-CAPTCHA, so this typically succeeds without a fresh challenge.
    if (candidates === null) {
      const url = buildSearchUrl(item.searchText)
      console.log('[Scholar] Overlay extraction unavailable; retrying via hidden webview')
      this.setPhase('loading', item.sourceId)
      this.rateLimiter.markRequest()
      try {
        const result = await this.loadAndExtract(url)
        if (superseded()) return
        if (result === 'captcha') {
          // Hit another CAPTCHA — re-enter captcha state without advancing.
          this.rateLimiter.onCaptcha()
          this.setPhase('captcha', item.sourceId)
          this.setStatus('captcha')
          this.callbacks?.onCaptcha(url)
          return
        }
        candidates = result
      } catch (err) {
        console.warn('[Scholar] Hidden-webview fallback failed:', err)
        candidates = []
      }
    }

    if (superseded()) return

    await this.enrichTopCandidate(candidates, item.searchText, item.sourceId, superseded)
    if (superseded()) return

    this.putCachedCandidates(item.searchText, candidates)

    // Always score, even with an empty candidate list, so the backend records
    // "Google Scholar" in databases_searched and the UI gets its GS link.
    // Overlap the next item's rate-limit wait with the backend scoring POST,
    // matching processNext().
    this.setPhase('scoring', item.sourceId)
    const scorePromise = api
      .scoreScholar(
        item.pdfId,
        item.sourceId,
        item.searchText,
        candidates,
        item.fullSourceText,
      )
      .catch((err) => {
        this.callbacks?.onError(item.sourceId, `Scoring error: ${err}`)
        return null
      })

    let nextSlotWait: Promise<void> | null = null
    const nextItem = this.queue[this.currentIndex + 1]
    if (
      nextItem &&
      !superseded() &&
      !this.callbacks?.shouldSkipItem?.(nextItem) &&
      this.getCachedCandidates(nextItem.searchText) === null
    ) {
      nextSlotWait = this.rateLimiter.waitForSlot()
    }

    const response = await scorePromise
    if (superseded()) return
    const bestMatchChanged = response ? (response.best_match_changed ?? response.updated) : false
    const updated = bestMatchChanged
    const decisionTag =
      response?.decision_tag ??
      response?.result?.decision_tag_override ??
      response?.result?.decision_tag ??
      null
    const previousDecisionTag = response?.previous_decision_tag ?? null
    if (updated) this.foundCount++
    this.callbacks?.onSourceDone({
      pdfId: item.pdfId,
      sourceId: item.sourceId,
      updated,
      bestMatchChanged,
      candidatesCount: candidates.length,
      decisionTag,
      previousDecisionTag,
      fromCache: false,
      skipped: false,
    })

    // Advance to next item
    this.currentIndex++
    this.callbacks?.onProgress(this.currentIndex, this.queue.length, this.foundCount)

    console.log(`[Scholar] Continuing to next (${this.currentIndex}/${this.queue.length})`)
    await this.processNext(gen, nextSlotWait)
  }

  private setStatus(status: ScholarScanStatus): void {
    this.status = status
    this.callbacks?.onStatusChange(status)
  }

  private setPhase(phase: ScholarScanPhase, sourceId: string | null): void {
    this.phase = phase
    this.callbacks?.onPhaseChange?.(phase, sourceId)
  }

  private async processNext(
    gen: number,
    initialNextSlotWait: Promise<void> | null = null,
  ): Promise<void> {
    const superseded = (): boolean => this.cancelRequested || gen !== this.scanGeneration
    // One rate-limit slot is "pre-reserved" by the previous iteration (or
    // resumeAfterCaptcha) during its scoring POST, so the wait runs concurrently
    // with the backend call instead of serially after it. null means "no
    // pre-reserved slot, call waitForSlot fresh" — used on the first iteration.
    let nextSlotWait: Promise<void> | null = initialNextSlotWait

    while (!superseded() && this.currentIndex < this.queue.length) {
      const item = this.queue[this.currentIndex]

      // Early-exit items that became Valid or Muaf while waiting in the queue
      // so we never waste a rate-limit slot or Scholar request on them.
      if (this.callbacks?.shouldSkipItem?.(item)) {
        this.callbacks.onSourceDone({
          pdfId: item.pdfId,
          sourceId: item.sourceId,
          updated: false,
          bestMatchChanged: false,
          candidatesCount: 0,
          decisionTag: null,
          previousDecisionTag: null,
          fromCache: false,
          skipped: true,
        })
        this.currentIndex++
        this.callbacks?.onProgress(this.currentIndex, this.queue.length, this.foundCount)
        continue
      }

      // Session cache hit: reuse previously fetched Scholar candidates for
      // identical normalized queries without hitting Google Scholar again.
      const cached = this.getCachedCandidates(item.searchText)
      let candidates: ScholarCandidate[] | 'captcha'
      let fromCache = false

      if (cached !== null) {
        candidates = cached
        fromCache = true
        console.log(`[Scholar] Cache hit (${candidates.length} candidates) for ${item.sourceId}`)
      } else {
        this.setPhase(this.rateLimiter.isInCaptchaCooldown() ? 'cooldown' : 'pacing', item.sourceId)
        if (nextSlotWait !== null) {
          await nextSlotWait
          nextSlotWait = null
        } else {
          await this.rateLimiter.waitForSlot()
        }
        if (superseded()) return

        // Re-check skip after sleeping in case the user marked Valid/Muaf
        // during the pacing delay.
        if (this.callbacks?.shouldSkipItem?.(item)) {
          this.callbacks.onSourceDone({
            pdfId: item.pdfId,
            sourceId: item.sourceId,
            updated: false,
            bestMatchChanged: false,
            candidatesCount: 0,
            decisionTag: null,
            previousDecisionTag: null,
            fromCache: false,
            skipped: true,
          })
          this.currentIndex++
          this.callbacks?.onProgress(this.currentIndex, this.queue.length, this.foundCount)
          continue
        }

        const url = buildSearchUrl(item.searchText)
        console.log(`[Scholar] Searching: ${url.substring(0, 120)}...`)
        this.setPhase('loading', item.sourceId)

        try {
          candidates = await this.loadAndExtract(url)
        } catch (err) {
          if (superseded()) return
          this.callbacks?.onError(item.sourceId, `${err}`)
          this.currentIndex++
          this.callbacks?.onProgress(this.currentIndex, this.queue.length, this.foundCount)
          continue
        }

        // A cancelled/stale load resolves []; scoring it would still mark
        // "Google Scholar" as searched for this source.
        if (superseded()) return

        if (candidates === 'captcha') {
          console.log('[Scholar] Got CAPTCHA')
          this.rateLimiter.onCaptcha()
          this.setPhase('captcha', item.sourceId)
          this.setStatus('captcha')
          this.callbacks?.onCaptcha(url)
          return // Will resume from resumeAfterCaptcha()
        }

        const enrichedCount = await this.enrichTopCandidate(candidates, item.searchText, item.sourceId, superseded)
        if (superseded()) return
        console.log(`[Scholar] Got ${candidates.length} candidates (${enrichedCount} with APA)`)
        this.putCachedCandidates(item.searchText, candidates)
      }

      // Kick off scoring in the background. Crucially, we also pre-reserve
      // the next iteration's rate-limit slot right now so that its 4–7 s
      // sleep runs in parallel with the ~100–500 ms scoring POST, instead
      // of serially after it. Only pre-reserve when the next item will
      // actually hit Scholar (exists, not skipped, not cached).
      // Always call scoreScholar — even with an empty candidate list — so the
      // backend records "Google Scholar" in databases_searched and broadcasts
      // it to the UI. Without this, a scanned-but-empty source has no GS link.
      this.setPhase('scoring', item.sourceId)
      const scorePromise = api
        .scoreScholar(
          item.pdfId,
          item.sourceId,
          item.searchText,
          candidates,
          item.fullSourceText,
        )
        .catch((err) => {
          this.callbacks?.onError(item.sourceId, `Scoring error: ${err}`)
          return null
        })

      const nextItem = this.queue[this.currentIndex + 1]
      if (
        nextItem &&
        !superseded() &&
        !this.callbacks?.shouldSkipItem?.(nextItem) &&
        this.getCachedCandidates(nextItem.searchText) === null
      ) {
        nextSlotWait = this.rateLimiter.waitForSlot()
      }

      const response = await scorePromise
      if (superseded()) return
      const bestMatchChanged = response ? (response.best_match_changed ?? response.updated) : false
      const updated = bestMatchChanged
      const decisionTag =
        response?.decision_tag ??
        response?.result?.decision_tag_override ??
        response?.result?.decision_tag ??
        null
      const previousDecisionTag = response?.previous_decision_tag ?? null
      if (updated) this.foundCount++
      this.callbacks?.onSourceDone({
        pdfId: item.pdfId,
        sourceId: item.sourceId,
        updated,
        bestMatchChanged,
        candidatesCount: candidates.length,
        decisionTag,
        previousDecisionTag,
        fromCache,
        skipped: false,
      })

      this.currentIndex++
      this.callbacks?.onProgress(this.currentIndex, this.queue.length, this.foundCount)
    }

    if (!superseded()) {
      this.setPhase('idle', null)
      this.setStatus('done')
    }
  }

  private async enrichTopCandidate(
    candidates: ScholarCandidate[],
    searchText: string,
    sourceId: string,
    superseded: () => boolean,
  ): Promise<number> {
    if (candidates.length === 0) return 0
    let topIdx = 0
    let topScore = -1
    for (let i = 0; i < candidates.length; i++) {
      const s = quickTitleScore(candidates[i].title, searchText)
      if (s > topScore) {
        topScore = s
        topIdx = i
      }
    }
    const top = candidates[topIdx]
    // Gate APA fetch on relevance and verify the hidden webview is on a
    // Scholar origin before burning waitForFollowUp() / markRequest() —
    // right after a CAPTCHA the hidden webview may still sit on a Google
    // sorry page where a relative `/scholar?...` fetch would 404 and also
    // reset lastRequest into a full post-CAPTCHA cooldown.
    if (shouldFetchApaForCandidate(top, searchText) && this.canFetchApaFromWebview()) {
      this.setPhase('fetching_apa', sourceId)
      await this.rateLimiter.waitForFollowUp()
      if (superseded()) return 0
      const apa = await this.fetchApaForCid(top.cid!)
      if (apa) {
        top.apa_citation = apa
        return 1
      }
    }
    return 0
  }

  private canFetchApaFromWebview(): boolean {
    const view = this.webview
    if (!view || typeof view.executeJavaScript !== 'function') return false
    if (typeof view.getURL === 'function') {
      const currentUrl = view.getURL()
      if (currentUrl && !isScholarHostUrl(currentUrl)) return false
    }
    return true
  }

  // Fetch APA citation for one cid via a short same-origin request inside
  // the active webview. Returns '' on timeout / CAPTCHA / parse failure —
  // caller falls back to scraped fields. Budgeted to 10 s so a stalled
  // fetch doesn't block the next page load.
  private async fetchApaForCid(cid: string): Promise<string> {
    const view = this.webview
    if (!view || typeof view.executeJavaScript !== 'function') return ''
    try {
      const script = buildFetchApaScript(cid)
      const result = await executeWithTimeout<string>(view, script, 10_000)
      return typeof result === 'string' ? result : ''
    } catch {
      return ''
    }
  }

  private loadAndExtract(url: string): Promise<ScholarCandidate[] | 'captcha'> {
    // Tear down any still-pending load from a cancelled or superseded call
    // before attaching fresh listeners to the shared hidden webview.
    this.abortActiveLoad?.()
    this.abortActiveLoad = null

    // Capture the generation at the start of this call; every async step
    // below re-checks it and bails silently if a newer call has taken over
    // the shared webview. This prevents the old closure from running JS
    // against a page that belongs to the *next* citation.
    const myGen = ++this.loadGeneration
    const isStale = (): boolean => this.loadGeneration !== myGen

    return new Promise((resolve, reject) => {
      const view = this.webview
      if (!view) {
        reject(new Error('No webview available'))
        return
      }

      let settled = false
      const cleanup = (): void => {
        if (this.abortActiveLoad === abort) this.abortActiveLoad = null
        try {
          view.removeEventListener('dom-ready', onDomReady)
          view.removeEventListener('did-stop-loading', onLoaded)
          view.removeEventListener('did-fail-load', onFailed)
        } catch {
          // ignore
        }
      }

      const timeoutId = setTimeout(() => {
        if (!settled) {
          settled = true
          cleanup()
          reject(new Error('Webview load timeout'))
        }
      }, 30000)

      const abort = (): void => {
        if (!settled) {
          settled = true
          clearTimeout(timeoutId)
          cleanup()
          resolve([])
        }
      }
      this.abortActiveLoad = abort

      // A main-frame load failure is not settled here: did-stop-loading always
      // follows, and the page may still be Google's CAPTCHA (served with an
      // error status). onLoaded probes it first and only rejects when the
      // page is neither a CAPTCHA nor a results page — otherwise a CAPTCHA
      // reported as a failed load silently skipped the source.
      let loadError: string | null = null
      const onFailed = (e: any): void => {
        if (settled) return
        // Sub-frame failures (ads, trackers) and ERR_ABORTED (-3, a superseded
        // navigation) don't mean the results page failed to load.
        if (e?.isMainFrame === false || e?.errorCode === -3) return
        loadError = e?.errorDescription || 'unknown'
      }

      const onLoaded = async (): Promise<void> => {
        if (settled) return
        settled = true
        clearTimeout(timeoutId)
        cleanup()
        if (isStale()) {
          resolve([])
          return
        }

        try {
          // Single async call: polls the DOM up to 2500ms for either a
          // CAPTCHA marker or result items, extracts in the same pass,
          // and returns as soon as either is found. Most Scholar result
          // pages resolve here in 200-500ms — the full 2.5s is only spent
          // on pages that never render (soft blocks, empty results).
          const extraction = await executeWithTimeout<any>(view, POLL_AND_EXTRACT_SCRIPT, 10_000)
          // Stale paths must still resolve — silently returning leaves the
          // caller's promise pending forever. Empty array is the safest
          // signal: callers either check cancelRequested or score against
          // [] (which costs one no-op POST at most).
          if (isStale()) {
            console.warn('[Scholar] stale onLoaded after extraction — discarding results')
            resolve([])
            return
          }
          if (extraction && extraction.captcha) {
            resolve('captcha')
            return
          }
          if (loadError !== null && !(extraction && Array.isArray(extraction.results) && extraction.results.length > 0)) {
            reject(new Error(`Load failed: ${loadError}`))
            return
          }
          if (extraction && Array.isArray(extraction.results)) {
            resolve(extraction.results)
            return
          }
          // Unexpected shape — dump the page (bounded by timeout) and return empty
          const debugInfo = await executeWithTimeout<unknown>(
            view,
            `({
            url: window.location.href,
            title: document.title,
            bodyLen: document.body?.innerText?.length || 0,
            html: document.documentElement.outerHTML.substring(0, 500)
          })`,
            5_000,
          )
          if (isStale()) {
            resolve([])
            return
          }
          console.warn('[Scholar] Extraction returned unexpected shape. Page info:', debugInfo)
          resolve([])
        } catch (err) {
          if (isStale()) {
            resolve([])
            return
          }
          reject(new Error(loadError !== null ? `Load failed: ${loadError}` : `Extraction failed: ${err}`))
        }
      }

      // Scholar's search results and CAPTCHA forms are server-rendered in the
      // initial HTML, so start extraction as soon as DOMContentLoaded fires
      // (while images/fonts continue loading naturally in the background to
      // keep the normal browser fingerprint). did-stop-loading remains hooked
      // as fallback for error pages or cases where dom-ready doesn't fire.
      const onDomReady = (): void => {
        if (settled || loadError !== null) return
        const currentUrl = typeof view.getURL === 'function' ? view.getURL() : ''
        if (currentUrl === 'about:blank') return
        void onLoaded()
      }

      view.addEventListener('dom-ready', onDomReady)
      view.addEventListener('did-stop-loading', onLoaded)
      view.addEventListener('did-fail-load', onFailed)

      try {
        if (typeof view.loadURL === 'function') {
          // loadURL's promise rejects when a navigation is superseded; real
          // failures arrive through did-fail-load, so the rejection itself
          // is only logged (it used to be an unhandled rejection).
          Promise.resolve(view.loadURL(url)).catch((err: unknown) => {
            console.debug('[Scholar] loadURL rejected:', err)
          })
        } else {
          view.src = url
        }
      } catch (err) {
        if (!settled) {
          settled = true
          clearTimeout(timeoutId)
          cleanup()
          reject(new Error(`Navigation failed: ${err}`))
        }
      }
    })
  }
}

function executeWithTimeout<T>(
  view: { executeJavaScript: (code: string) => Promise<unknown> },
  script: string,
  timeoutMs: number,
): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error(`executeJavaScript timeout (${timeoutMs}ms)`)), timeoutMs)
  })
  return Promise.race([view.executeJavaScript(script) as Promise<T>, timeout]).finally(() => {
    if (timer !== undefined) clearTimeout(timer)
  })
}

// Singleton instance
export const scholarScanner = new ScholarScanner()
