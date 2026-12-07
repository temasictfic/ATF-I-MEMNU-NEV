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
  defaultTagOn,
  effectiveTagOn,
  classifyDecisionFromTags,
  effectiveDecisionTag,
  shouldAutoScholarScan,
  shouldVerifyNonValid,
} = await import('../src/lib/verification/tagState.ts')

const BASE_MATCH = {
  authors: ['Alice Smith'],
  year: 2022,
  journal: 'Nature',
  doi: '10.1000/abc',
}

test('defaultTagOn reflects problem_tags only when best_match is present', () => {
  assert.equal(defaultTagOn(undefined, 'authors'), false)
  assert.equal(defaultTagOn({ problem_tags: ['!authors'] }, 'authors'), false)

  const res = { problem_tags: ['!authors', '!year'], best_match: BASE_MATCH }
  assert.equal(defaultTagOn(res, 'authors'), true)
  assert.equal(defaultTagOn(res, 'year'), true)
  assert.equal(defaultTagOn(res, 'title'), false)
  assert.equal(defaultTagOn(res, 'journal'), false)
  assert.equal(defaultTagOn(res, 'doi/arXiv'), false)
})

test('effectiveTagOn respects per-tag overrides', () => {
  const res = {
    problem_tags: ['!authors'],
    best_match: BASE_MATCH,
    tag_overrides: { authors: false, title: true },
  }
  assert.equal(effectiveTagOn(res, 'authors'), false)
  assert.equal(effectiveTagOn(res, 'title'), true)
  assert.equal(effectiveTagOn(res, 'journal'), false)
})

test('classifyDecisionFromTags classifies valid, citation, and fabricated accurately', () => {
  // No best_match -> fabricated
  assert.equal(classifyDecisionFromTags(undefined), 'fabricated')
  assert.equal(classifyDecisionFromTags({ problem_tags: [] }), 'fabricated')

  // Authors + title + journal match -> valid (even if !year is present)
  assert.equal(
    classifyDecisionFromTags({ problem_tags: ['!year'], best_match: BASE_MATCH }),
    'valid',
  )

  // Title matches, authors/journal disagree -> citation
  assert.equal(
    classifyDecisionFromTags({ problem_tags: ['!authors', '!journal'], best_match: BASE_MATCH }),
    'citation',
  )

  // Title disagrees, authors match + populated journal -> citation
  assert.equal(
    classifyDecisionFromTags({ problem_tags: ['!title'], best_match: BASE_MATCH }),
    'citation',
  )

  // Title disagrees, authors match, but both journal & doi are missing -> fabricated
  assert.equal(
    classifyDecisionFromTags({
      problem_tags: ['!title'],
      best_match: { authors: ['Alice Smith'], year: 2022, journal: '', doi: null },
    }),
    'fabricated',
  )

  // All core fields disagree -> fabricated
  assert.equal(
    classifyDecisionFromTags({
      problem_tags: ['!authors', '!title', '!journal', '!doi/arXiv'],
      best_match: BASE_MATCH,
    }),
    'fabricated',
  )
})

test('effectiveDecisionTag prefers manual decision_tag_override over tag-derived decision', () => {
  const res = {
    problem_tags: ['!authors', '!title', '!journal'],
    best_match: BASE_MATCH,
    decision_tag_override: 'valid',
  }
  assert.equal(effectiveDecisionTag(res), 'valid')
  assert.equal(effectiveDecisionTag({ ...res, decision_tag_override: null }), 'fabricated')
})

test('shouldAutoScholarScan selects settled Citation and Fabricated sources regardless of status', () => {
  // Missing or unsettled results are never auto-scanned
  assert.equal(shouldAutoScholarScan(undefined), false)
  assert.equal(shouldAutoScholarScan({ status: 'pending', problem_tags: [] }), false)
  assert.equal(shouldAutoScholarScan({ status: 'in_progress', problem_tags: [] }), false)

  // Valid sources are skipped even if status is medium or low
  assert.equal(
    shouldAutoScholarScan({ status: 'high', problem_tags: [], best_match: BASE_MATCH }),
    false,
  )
  assert.equal(
    shouldAutoScholarScan({ status: 'medium', problem_tags: ['!year'], best_match: BASE_MATCH }),
    false,
  )

  // Citation sources are scanned even when status is high
  assert.equal(
    shouldAutoScholarScan({ status: 'high', problem_tags: ['!journal'], best_match: BASE_MATCH }),
    true,
  )

  // Fabricated sources are scanned
  assert.equal(
    shouldAutoScholarScan({ status: 'low', problem_tags: [] }),
    true,
  )
  assert.equal(
    shouldAutoScholarScan({
      status: 'medium',
      problem_tags: ['!authors', '!title', '!journal', '!doi/arXiv'],
      best_match: BASE_MATCH,
    }),
    true,
  )

  // Respects manual decision_tag_override
  assert.equal(
    shouldAutoScholarScan({
      status: 'low',
      problem_tags: [],
      decision_tag_override: 'valid',
    }),
    false,
  )
  assert.equal(
    shouldAutoScholarScan({
      status: 'high',
      problem_tags: [],
      best_match: BASE_MATCH,
      decision_tag_override: 'citation',
    }),
    true,
  )
})

test('shouldVerifyNonValid skips settled Valid sources and includes Citation, Fabricated, and unverified ones', () => {
  // Unverified / unsettled sources are included
  assert.equal(shouldVerifyNonValid(undefined), true)
  assert.equal(shouldVerifyNonValid({ status: 'pending', problem_tags: [] }), true)
  assert.equal(shouldVerifyNonValid({ status: 'in_progress', problem_tags: [] }), true)

  // Settled Valid sources are skipped regardless of status
  assert.equal(
    shouldVerifyNonValid({ status: 'high', problem_tags: [], best_match: BASE_MATCH }),
    false,
  )
  assert.equal(
    shouldVerifyNonValid({ status: 'medium', problem_tags: ['!year'], best_match: BASE_MATCH }),
    false,
  )

  // Settled Citation and Fabricated sources are included regardless of status
  assert.equal(
    shouldVerifyNonValid({ status: 'high', problem_tags: ['!journal'], best_match: BASE_MATCH }),
    true,
  )
  assert.equal(
    shouldVerifyNonValid({ status: 'low', problem_tags: [] }),
    true,
  )

  // Respects manual decision_tag_override
  assert.equal(
    shouldVerifyNonValid({ status: 'low', problem_tags: [], decision_tag_override: 'valid' }),
    false,
  )
  assert.equal(
    shouldVerifyNonValid({
      status: 'high',
      problem_tags: [],
      best_match: BASE_MATCH,
      decision_tag_override: 'fabricated',
    }),
    true,
  )
})
