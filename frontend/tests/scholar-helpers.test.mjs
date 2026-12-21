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
  APA_ENRICH_MIN_SCORE,
  quickTitleScore,
  shouldFetchApaForCandidate,
  normalizeScholarQueryKey,
  extractQueryFromScholarUrl,
  parseScrapedScholarJournal,
  isScholarHostUrl,
} = await import('../src/lib/services/scholar-helpers.ts')

test('quickTitleScore ranks strong overlap high and unrelated titles low', () => {
  const exact = quickTitleScore(
    'Deep Learning for Citation Verification',
    'Deep Learning for Citation Verification',
  )
  assert.equal(exact, 1)

  const partial = quickTitleScore(
    'Deep Learning for Citation…',
    'Deep Learning for Citation Verification in Academic Papers',
  )
  assert.ok(partial >= APA_ENRICH_MIN_SCORE)

  const unrelated = quickTitleScore(
    'Quantum Mechanics of Superconductors',
    'Deep Learning for Citation Verification',
  )
  assert.ok(unrelated < APA_ENRICH_MIN_SCORE)
})

test('shouldFetchApaForCandidate gates APA fetch on truncation, cid, and relevance', () => {
  const searchText = 'Deep Learning for Citation Verification'

  assert.equal(
    shouldFetchApaForCandidate(
      { title: 'Deep Learning for Citation…', scraped_truncated: true, cid: 'abc123' },
      searchText,
    ),
    true,
  )

  // Unrelated truncated hit must NOT trigger an extra Scholar request
  assert.equal(
    shouldFetchApaForCandidate(
      { title: 'Completely Different Study…', scraped_truncated: true, cid: 'abc123' },
      searchText,
    ),
    false,
  )

  // Non-truncated or missing cid skips APA
  assert.equal(
    shouldFetchApaForCandidate(
      { title: 'Deep Learning for Citation Verification', scraped_truncated: false, cid: 'abc123' },
      searchText,
    ),
    false,
  )
  assert.equal(
    shouldFetchApaForCandidate(
      { title: 'Deep Learning for Citation…', scraped_truncated: true, cid: '' },
      searchText,
    ),
    false,
  )
})

test('normalizeScholarQueryKey folds whitespace, case, and respects 300 char cap', () => {
  assert.equal(
    normalizeScholarQueryKey('  Deep   Learning\nFor  AI  '),
    'deep learning for ai',
  )
  const longText = 'a'.repeat(350)
  assert.equal(normalizeScholarQueryKey(longText).length, 300)
})

test('extractQueryFromScholarUrl decodes q param cleanly and handles invalid URLs', () => {
  assert.equal(
    extractQueryFromScholarUrl('https://scholar.google.com/scholar?q=Deep+Learning+for+AI'),
    'Deep Learning for AI',
  )
  assert.equal(
    extractQueryFromScholarUrl('https://scholar.google.com/scholar?lookup=0&q=Turkish+%C4%B0klim'),
    'Turkish İklim',
  )
  assert.equal(extractQueryFromScholarUrl(''), '')
  assert.equal(extractQueryFromScholarUrl(undefined), '')
  assert.equal(extractQueryFromScholarUrl('not a url'), '')
})

test('parseScrapedScholarJournal extracts clean journal when not truncated', () => {
  assert.equal(
    parseScrapedScholarJournal('J Smith, A Jones - Journal of AI, 2023 - springer.com'),
    'Journal of AI',
  )
  assert.equal(
    parseScrapedScholarJournal('J Smith - Nature - nature.com'),
    'Nature',
  )
  // Truncated middle segment is left empty so APA enrichment handles it
  assert.equal(
    parseScrapedScholarJournal('J Smith - Journal of Artificial Intel…, 2023 - Elsevier'),
    '',
  )
  // Bare year without venue name
  assert.equal(
    parseScrapedScholarJournal('J Smith - 2023 - arxiv.org'),
    '',
  )
})

test('isScholarHostUrl accepts Scholar hosts and rejects sorry/non-Scholar URLs', () => {
  assert.equal(isScholarHostUrl('https://scholar.google.com/scholar?lookup=0&q=test'), true)
  assert.equal(isScholarHostUrl('https://scholar.google.com.tr/scholar?q=test'), true)
  assert.equal(isScholarHostUrl('https://scholar.google.co.uk/scholar?q=test'), true)
  assert.equal(isScholarHostUrl('https://scholar.google.de/scholar?q=test'), true)

  // Google CAPTCHA / sorry redirects must return false even if continue= contains scholar.google.com
  assert.equal(
    isScholarHostUrl('https://www.google.com/sorry/index?continue=https://scholar.google.com/scholar?q=test'),
    false,
  )
  assert.equal(
    isScholarHostUrl('https://sorry.google.com/sorry/index?continue=https://scholar.google.com/scholar?q=test'),
    false,
  )
  assert.equal(isScholarHostUrl('https://accounts.google.com/ServiceLogin'), false)
  assert.equal(isScholarHostUrl('https://scholar.google.com.evil.com/scholar'), false)
  assert.equal(isScholarHostUrl('about:blank'), false)
  assert.equal(isScholarHostUrl(''), false)
  assert.equal(isScholarHostUrl(null), false)
  assert.equal(isScholarHostUrl(undefined), false)
})
