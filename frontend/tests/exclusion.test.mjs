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

const { parseExclusionList, foldExclusionText } = await import('../src/lib/utils/exclusion-list.ts')
const { computeExclusion } = await import('../src/lib/verification/exclusion.ts')

const REASONS = {
  userDisabled: 'Disabled by user',
  nonDoiUrl: 'Non-DOI URL',
  yearBefore: 'Published before cutoff',
}

test('foldExclusionText handles Turkish İ/ı and English I/i without conflict', () => {
  assert.equal(foldExclusionText('TÜİK'), foldExclusionText('tüik'))
  assert.equal(foldExclusionText('İSTANBUL'), foldExclusionText('istanbul'))
  assert.equal(foldExclusionText('CUMHURBAŞKANLIĞI'), foldExclusionText('Cumhurbaşkanlığı'))
  assert.equal(foldExclusionText('INTERNATIONAL'), foldExclusionText('international'))
  assert.equal(foldExclusionText('ISBN'), foldExclusionText('isbn'))
})

test('parseExclusionList parses directives, domains, comments, and Turkish words', () => {
  const tsv = [
    '# comment line',
    '',
    '@year-before 2001\tPre-2001',
    '@non-doi-url\tWeb link',
    '@unknown-directive\tIgnored',
    'nature.com',
    'TÜİK\tKurum',
    'Cumhurbaşkanlığı\tKurum',
  ].join('\n')

  const entries = parseExclusionList(tsv)
  assert.equal(entries.length, 5)
  assert.deepEqual(entries[0], { word: '@year-before', reason: 'Pre-2001', kind: 'year-before', yearBefore: 2001 })
  assert.deepEqual(entries[1], { word: '@non-doi-url', reason: 'Web link', kind: 'non-doi-url' })
  assert.deepEqual(entries[2], { word: 'nature.com', reason: '', kind: 'non-doi-domain', domain: 'nature.com' })
  assert.equal(entries[3].word, 'tüik')
  assert.equal(entries[4].word, 'cumhurbaşkanliği')
})

test('computeExclusion matches Turkish İ/ı regardless of casing', () => {
  const entries = parseExclusionList('TÜİK\tKurum\nİstanbul Üniversitesi\tÜniversite\nCumhurbaşkanlığı\tKurum')

  const r1 = computeExclusion('Tüik (2023). Nüfus İstatistikleri.', undefined, entries, REASONS)
  assert.deepEqual(r1, { excluded: true, reason: 'Kurum', kind: 'word' })

  const r2 = computeExclusion('İSTANBUL ÜNİVERSİTESİ (2022). Rapor.', undefined, entries, REASONS)
  assert.deepEqual(r2, { excluded: true, reason: 'Üniversite', kind: 'word' })

  const r3 = computeExclusion('CUMHURBAŞKANLIĞI (2024). Strateji Belgesi.', undefined, entries, REASONS)
  assert.deepEqual(r3, { excluded: true, reason: 'Kurum', kind: 'word' })
})

test('computeExclusion handles @year-before, @non-doi-url, domain allowlist, and user overrides', () => {
  const entries = parseExclusionList([
    '@year-before 2001\tPre-2001',
    '@non-doi-url\tNon-DOI link',
    'nature.com',
  ].join('\n'))

  // Year before cutoff
  assert.deepEqual(
    computeExclusion('Smith, J. (1998). Classic Paper. Journal.', undefined, entries, REASONS),
    { excluded: true, reason: 'Pre-2001', kind: 'year-before' },
  )
  assert.deepEqual(
    computeExclusion('Smith, J. (2001). Newer Paper. Journal.', undefined, entries, REASONS),
    { excluded: false },
  )

  // Non-DOI URL excluded, DOI URL and allowlisted subdomain kept
  assert.deepEqual(
    computeExclusion('Blog (2022). Post. https://example.org/post', undefined, entries, REASONS),
    { excluded: true, reason: 'Non-DOI link', kind: 'non-doi-url' },
  )
  assert.deepEqual(
    computeExclusion('Smith (2022). Paper. https://doi.org/10.1000/xyz', undefined, entries, REASONS),
    { excluded: false },
  )
  assert.deepEqual(
    computeExclusion('Smith (2022). Paper. https://www.nature.com/articles/s41586', undefined, entries, REASONS),
    { excluded: false },
  )

  // User override=true forces inclusion even on auto-Muaf
  assert.deepEqual(
    computeExclusion('Smith, J. (1998). Classic Paper.', true, entries, REASONS),
    { excluded: false },
  )
  // User override=false excludes normal source with userDisabled reason
  assert.deepEqual(
    computeExclusion('Smith, J. (2022). Normal Paper.', false, entries, REASONS),
    { excluded: true, reason: REASONS.userDisabled, kind: 'user' },
  )
})
