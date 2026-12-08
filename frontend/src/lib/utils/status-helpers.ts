// Shared mappings between verification/parse status values and UI presentation
// (color, icon, label). Single source of truth so ParsingPage, VerificationPage,
// and the PDF report writer can't drift apart.

import type { DbCheckEntry, MatchResult, VerificationResult } from '../api/types'
import { DB_SCORE_HEX, DB_SCORE_RGB, STATUS_HEX, STATUS_RGB } from '../constants/colors'
import {
  STATUS_HIGH_THRESHOLD,
  STATUS_MEDIUM_THRESHOLD,
} from '../constants/scoring'

type RgbTuple = readonly [number, number, number]

// --- Parsing-page status (PdfDocument.status) ---

export function parseStatusIcon(status: string): string {
  switch (status) {
    case 'approved': return '✓'
    case 'parsed':   return '?'
    case 'parsing':  return '◌'
    case 'error':    return '✕'
    default:         return '◌'
  }
}

export function parseStatusColor(status: string): string {
  switch (status) {
    case 'approved': return DB_SCORE_HEX.high
    case 'parsed':   return DB_SCORE_HEX.medium
    case 'error':    return DB_SCORE_HEX.low
    default:         return STATUS_HEX.neutral
  }
}

// --- Verification-page status (VerificationResult.status) ---

export function verifyStatusColor(result: VerificationResult | undefined): string {
  if (!result) return STATUS_HEX.pending
  switch (result.status) {
    case 'high':        return STATUS_HEX.high
    case 'medium':      return STATUS_HEX.medium
    case 'low':         return STATUS_HEX.low
    case 'in_progress': return STATUS_HEX.in_progress
    default:            return STATUS_HEX.neutral
  }
}

// --- Per-database score → UI presentation ---

export function dbScoreIcon(score: number): string {
  if (score >= STATUS_HIGH_THRESHOLD) return '✓'
  if (score >= STATUS_MEDIUM_THRESHOLD) return '~'
  return '✕'
}

export function dbScoreColor(score: number): string {
  if (score >= STATUS_HIGH_THRESHOLD) return DB_SCORE_HEX.high
  if (score >= STATUS_MEDIUM_THRESHOLD) return DB_SCORE_HEX.medium
  return DB_SCORE_HEX.low
}

export function scoreToBand(score: number): 'high' | 'medium' | 'low' {
  if (score >= STATUS_HIGH_THRESHOLD) return 'high'
  if (score >= STATUS_MEDIUM_THRESHOLD) return 'medium'
  return 'low'
}

/**
 * Insert or replace a database's progress entry in `checkedDbs`.
 *
 * The backend runs a short-timeout retry pass for DBs that timed out or were
 * rate-limited on the main pass, broadcasting a second `verify_db_checked`
 * event for the same database. Replacing in-place keeps one authoritative
 * entry per database so `.find()` shows the retry's score band instead of
 * the stale `rate_limited` / `timeout` dot and searched counts don't double.
 */
export function upsertDbCheck(
  checkedDbs: DbCheckEntry[],
  entry: DbCheckEntry,
): DbCheckEntry[] {
  const idx = checkedDbs.findIndex(d => d.name === entry.name)
  if (idx < 0) return [...checkedDbs, entry]
  return checkedDbs.map((d, i) => (i === idx ? entry : d))
}

/**
 * Reconcile existing `checkedDbs` entries with settled `all_results`.
 *
 * Guarantees that any database present in `all_results` with a scored match
 * displays its score band rather than a stale failure status (e.g. if a retry
 * event was missed before `verify_source_done`). Only updates entries already
 * present in `checkedDbs` so it never inflates searched counts or invents
 * progress dots for cached/non-pipeline databases like Google Scholar.
 */
export function reconcileCheckedDbsWithResults(
  checkedDbs: DbCheckEntry[],
  allResults: Pick<MatchResult, 'database' | 'score' | 'search_url'>[],
): DbCheckEntry[] {
  if (checkedDbs.length === 0 || allResults.length === 0) return checkedDbs
  const byDb = new Map<string, Pick<MatchResult, 'database' | 'score' | 'search_url'>>()
  for (const m of allResults) {
    const existing = byDb.get(m.database)
    if (!existing || m.score > existing.score) {
      byDb.set(m.database, m)
    }
  }
  let changed = false
  const next = checkedDbs.map(entry => {
    const match = byDb.get(entry.name)
    if (!match) return entry
    const band = scoreToBand(match.score)
    const searchUrl = match.search_url || entry.searchUrl
    if (entry.status === band && entry.errorMessage === undefined && entry.searchUrl === searchUrl) {
      return entry
    }
    changed = true
    return {
      name: entry.name,
      status: band,
      searchUrl,
      errorMessage: undefined,
    }
  })
  return changed ? next : checkedDbs
}

// --- RGB tuple variants (for pdf-lib export) ---
// Same threshold/mapping logic as the hex variants above, returning [r, g, b]
// floats so the report writer can wrap them with pdf-lib's `rgb()` without
// re-implementing the threshold checks.

export function verifyStatusRgbTuple(status: string): RgbTuple {
  switch (status) {
    case 'high':        return STATUS_RGB.high
    case 'medium':      return STATUS_RGB.medium
    case 'low':         return STATUS_RGB.low
    case 'in_progress': return STATUS_RGB.in_progress
    case 'pending':     return STATUS_RGB.pending
    default:            return STATUS_RGB.neutral
  }
}

export function dbScoreRgbTuple(score: number): RgbTuple {
  if (score >= STATUS_HIGH_THRESHOLD) return DB_SCORE_RGB.high
  if (score >= STATUS_MEDIUM_THRESHOLD) return DB_SCORE_RGB.medium
  return DB_SCORE_RGB.low
}
