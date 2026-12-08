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
  scoreToBand,
  upsertDbCheck,
  reconcileCheckedDbsWithResults,
} = await import('../src/lib/utils/status-helpers.ts')

test('scoreToBand maps composite scores to canonical high/medium/low bands', () => {
  assert.equal(scoreToBand(0.95), 'high')
  assert.equal(scoreToBand(0.75), 'high')
  assert.equal(scoreToBand(0.74), 'medium')
  assert.equal(scoreToBand(0.5), 'medium')
  assert.equal(scoreToBand(0.49), 'low')
  assert.equal(scoreToBand(0), 'low')
})

test('upsertDbCheck replaces an earlier rate_limited/timeout entry in-place on retry', () => {
  const initial = [
    { name: 'Crossref', status: 'rate_limited', searchUrl: 'https://crossref.org/fallback' },
    { name: 'OpenAlex', status: 'no_match', searchUrl: 'https://openalex.org/q' },
  ]
  const retryResult = {
    name: 'Crossref',
    status: 'high',
    searchUrl: 'https://crossref.org/match',
    errorMessage: undefined,
  }

  const updated = upsertDbCheck(initial, retryResult)
  assert.equal(updated.length, 2)
  assert.deepEqual(updated[0], retryResult)
  assert.deepEqual(updated[1], initial[1])
  assert.equal(updated.find(d => d.name === 'Crossref')?.status, 'high')
})

test('upsertDbCheck appends entries for databases not yet seen', () => {
  const initial = [{ name: 'Crossref', status: 'medium', searchUrl: '' }]
  const added = { name: 'PubMed', status: 'low', searchUrl: '' }
  const updated = upsertDbCheck(initial, added)
  assert.equal(updated.length, 2)
  assert.deepEqual(updated[1], added)
})

test('reconcileCheckedDbsWithResults updates stale failure dots from settled matches without adding extra entries', () => {
  const checked = [
    { name: 'Crossref', status: 'rate_limited', searchUrl: 'https://crossref.org/old', errorMessage: '429' },
    { name: 'OpenAlex', status: 'timeout', searchUrl: 'https://openalex.org/old', errorMessage: 'Timeout' },
    { name: 'PubMed', status: 'no_match', searchUrl: 'https://pubmed.org/q' },
  ]
  const allResults = [
    { database: 'Crossref', score: 0.91, search_url: 'https://crossref.org/new' },
    { database: 'OpenAlex', score: 0.62, search_url: '' },
    { database: 'Google Scholar', score: 0.88, search_url: 'https://scholar.google.com/q' },
  ]

  const reconciled = reconcileCheckedDbsWithResults(checked, allResults)
  assert.equal(reconciled.length, 3)
  assert.deepEqual(reconciled[0], {
    name: 'Crossref',
    status: 'high',
    searchUrl: 'https://crossref.org/new',
    errorMessage: undefined,
  })
  assert.deepEqual(reconciled[1], {
    name: 'OpenAlex',
    status: 'medium',
    searchUrl: 'https://openalex.org/old',
    errorMessage: undefined,
  })
  assert.deepEqual(reconciled[2], checked[2])
})

test('reconcileCheckedDbsWithResults leaves empty checkedDbs untouched', () => {
  const empty = []
  const out = reconcileCheckedDbsWithResults(empty, [
    { database: 'Crossref', score: 0.9, search_url: 'https://crossref.org' },
  ])
  assert.equal(out, empty)
})
