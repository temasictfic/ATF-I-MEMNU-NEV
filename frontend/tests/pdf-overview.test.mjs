import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { test } from 'node:test'

// Resolve extensionless relative imports used by Vite/bundler TS sources.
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

const { hasSettledDecisions, selectPdfOverview } = await import('../src/lib/components/verification/pdf-overview.ts')

function makeResult(sourceId, status, opts = {}) {
  return {
    source_id: sourceId,
    status,
    problem_tags: opts.problem_tags ?? [],
    url_liveness: {},
    best_match: opts.best_match,
    all_results: opts.best_match ? [opts.best_match] : [],
    databases_searched: opts.databases_searched ?? ['Crossref'],
    decision_tag_override: opts.decision_tag_override ?? null,
    tag_overrides: opts.tag_overrides ?? {},
  }
}

const VALID_MATCH = {
  title: 'Paper Title',
  authors: ['Alice Smith'],
  year: 2022,
  journal: 'Nature',
  doi: '10.1000/test',
  database: 'Crossref',
  score: 0.95,
  raw_score: 0.95,
  match_details: { title_similarity: 0.98, author_match: 1, year_match: 1 },
}

const CITATION_MATCH = {
  title: 'Paper Title',
  authors: ['Bob Jones'],
  year: 2022,
  journal: 'Other Journal',
  doi: '10.1000/other',
  database: 'Crossref',
  score: 0.72,
  raw_score: 0.72,
  match_details: { title_similarity: 0.92, author_match: 0, year_match: 1 },
}

test('selectPdfOverview excludes Muaf sources and stale result IDs', () => {
  const sources = [
    { id: 's_valid', text: 'Smith (2022). Paper Title. Nature.' },
    { id: 's_citation', text: 'Smith (2022). Paper Title. Wrong Journal.' },
    { id: 's_fabricated', text: 'Unknown (2023). Invented Reference.' },
    { id: 's_muaf_word', text: 'World Health Organization (2021). Annual Report.' },
    { id: 's_muaf_url', text: 'Example Site (2021). https://example.org/report' },
    { id: 's_muaf_year', text: 'Classic Author (1985). Old Book.' },
    { id: 's_muaf_user', text: 'Disabled Ref (2022). Some Paper.' },
    { id: 's_force_enabled', text: 'World Health Organization (2021). Forced Ref.' },
  ]

  const resultsByPdf = {
    pdf1: {
      s_valid: makeResult('s_valid', 'high', { best_match: VALID_MATCH }),
      s_citation: makeResult('s_citation', 'medium', {
        best_match: CITATION_MATCH,
        problem_tags: ['!authors', '!journal'],
      }),
      s_fabricated: makeResult('s_fabricated', 'low'),
      // Cached results on Muaf sources must NOT inflate counts
      s_muaf_word: makeResult('s_muaf_word', 'low'),
      s_muaf_url: makeResult('s_muaf_url', 'medium', {
        best_match: CITATION_MATCH,
        problem_tags: ['!authors'],
      }),
      s_muaf_year: makeResult('s_muaf_year', 'low'),
      s_muaf_user: makeResult('s_muaf_user', 'low'),
      // Force-enabled overrides auto-Muaf word rule
      s_force_enabled: makeResult('s_force_enabled', 'low'),
      // Stale source ID no longer in sourcesByPdf must NOT be counted
      s_stale_deleted: makeResult('s_stale_deleted', 'low'),
    },
  }

  const exclusionEntries = [
    { kind: 'word', word: 'world health organization', reason: 'WHO' },
    { kind: 'non-doi-url', reason: 'URL' },
    { kind: 'year-before', yearBefore: 1990, reason: 'Old' },
  ]

  const overview = selectPdfOverview(
    {
      resultsByPdf,
      priorResultsByPdf: {},
      verifyTexts: {},
      enabledSources: {
        s_muaf_user: false,
        s_force_enabled: true,
      },
    },
    { pdf1: sources },
    exclusionEntries,
  )

  assert.deepEqual(overview.pdf1, {
    running: false,
    hasResults: true,
    high: 1,
    medium: 1,
    low: 2,
    valid: 1,
    citation: 1,
    fabricated: 2,
  })
})

test('selectPdfOverview keeps entry identity when counts do not change', () => {
  const sources = [{ id: 's1', text: 'Smith (2022). Paper Title.' }]
  const r1 = makeResult('s1', 'high', { best_match: VALID_MATCH })
  const r2 = makeResult('s1', 'high', { best_match: VALID_MATCH, databases_searched: ['Crossref', 'OpenAlex'] })

  const first = selectPdfOverview(
    { resultsByPdf: { pdf2: { s1: r1 } }, priorResultsByPdf: {} },
    { pdf2: sources },
    [],
  )
  const second = selectPdfOverview(
    { resultsByPdf: { pdf2: { s1: r2 } }, priorResultsByPdf: {} },
    { pdf2: sources },
    [],
  )

  assert.strictEqual(first.pdf2, second.pdf2)
})

test('selectPdfOverview matches sanitized ML prediction keys for unopened numbered PDFs', async () => {
  const { buildExclusionConfig, normalizeExclusionCacheKey } = await import(
    '../src/lib/verification/exclusion.ts'
  )
  const sources = [
    { id: 's_book', text: '[1] Hatcher, A. (2002). Algebraic Topology. Cambridge University Press.' },
    { id: 's_article', text: '[2] Smith, J. (2022). Paper Title. Nature.' },
  ]
  const resultsByPdf = {
    pdf_unopened: {
      s_book: makeResult('s_book', 'low'),
      s_article: makeResult('s_article', 'high', { best_match: VALID_MATCH }),
    },
  }
  const config = buildExclusionConfig({ exclusion_mode: 'ml' }, true)
  const mlPredictions = {
    [normalizeExclusionCacheKey('Hatcher, A. (2002). Algebraic Topology. Cambridge University Press.')]: {
      category: 'book',
      confidence: 0.96,
    },
    [normalizeExclusionCacheKey('Smith, J. (2022). Paper Title. Nature.')]: {
      category: 'journal_article',
      confidence: 0.98,
    },
  }

  const overview = selectPdfOverview(
    { resultsByPdf, priorResultsByPdf: {}, verifyTexts: {} },
    { pdf_unopened: sources },
    [],
    config,
    mlPredictions,
  )

  assert.deepEqual(overview.pdf_unopened, {
    running: false,
    hasResults: true,
    high: 1,
    medium: 0,
    low: 0,
    valid: 1,
    citation: 0,
    fabricated: 0,
  })
})

test('hasSettledDecisions is false for unverified, in-progress-only, and all-excluded PDFs', () => {
  assert.equal(hasSettledDecisions(undefined), false)

  const sources = [
    { id: 's1', text: 'Smith (2022). Paper Title. Nature.' },
    { id: 's2', text: 'World Health Organization (2021). Annual Report.' },
  ]
  const exclusions = [{ kind: 'word', word: 'world health organization', reason: 'WHO' }]

  // First-time in_progress without prior snapshot has no settled decision yet
  const runningOnly = selectPdfOverview(
    { resultsByPdf: { pdf_run: { s1: makeResult('s1', 'in_progress') } }, priorResultsByPdf: {} },
    { pdf_run: sources },
    exclusions,
  )
  assert.equal(runningOnly.pdf_run.hasResults, true)
  assert.equal(hasSettledDecisions(runningOnly.pdf_run), false)

  // Results only on excluded sources do not count as filterable decisions
  const excludedOnly = selectPdfOverview(
    { resultsByPdf: { pdf_excl: { s2: makeResult('s2', 'low') } }, priorResultsByPdf: {} },
    { pdf_excl: sources },
    exclusions,
  )
  assert.equal(hasSettledDecisions(excludedOnly.pdf_excl), false)

  // Settled Valid source enables the filter
  const settled = selectPdfOverview(
    { resultsByPdf: { pdf_ok: { s1: makeResult('s1', 'high', { best_match: VALID_MATCH }) } }, priorResultsByPdf: {} },
    { pdf_ok: sources },
    exclusions,
  )
  assert.equal(hasSettledDecisions(settled.pdf_ok), true)

  // Re-verify keeps prior settled counts so the filter stays available
  const rerunning = selectPdfOverview(
    {
      resultsByPdf: { pdf_rerun: { s1: makeResult('s1', 'in_progress') } },
      priorResultsByPdf: { pdf_rerun: { s1: makeResult('s1', 'high', { best_match: VALID_MATCH }) } },
    },
    { pdf_rerun: sources },
    exclusions,
  )
  assert.equal(hasSettledDecisions(rerunning.pdf_rerun), true)
})
