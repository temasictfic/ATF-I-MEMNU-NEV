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
const { computeExclusion, buildExclusionConfig, getBulkEnableTransition } = await import('../src/lib/verification/exclusion.ts')

const REASONS = {
  userDisabled: 'Disabled by user',
  nonDoiUrl: 'Non-DOI URL',
  yearBefore: 'Published before cutoff',
  yearBeforeWithYear: (y) => `Published before ${y}`,
  categories: {
    proceedings_article: 'Conference Proceeding',
    book: 'Book / Chapter',
    dataset: 'Dataset',
    thesis: 'Thesis',
    patent: 'Patent',
    preprint: 'Preprint',
    report_other: 'Report / Other',
  },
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


test('computeExclusion hybrid ML mode honors per-category toggles, confidence floor, year cutoff, and synced non-DOI domains', () => {
  // Legacy sheet has word rules + bare domain allowlist; in ML mode ONLY bare-domain
  // entries apply to non-DOI URLs while word rules are ignored (fixing false positives!).
  const entries = parseExclusionList([
    '@year-before 2001\tPre-2001',
    '@non-doi-url\tNon-DOI link',
    'nature.com',
    'OECD\tDiğer',
    'Conference\tBildiri',
  ].join('\n'))

  const mlCfg = buildExclusionConfig({
    exclusion_mode: 'ml',
    exclusion_categories: { proceedings_article: true, book: true, dataset: true, thesis: false },
    exclusion_confidence_threshold: 0.70,
    exclusion_year_before_enabled: true,
    exclusion_year_before: 2010,
    exclusion_non_doi_url_enabled: true,
  }, true)

  // Hard negative journal article mentioning "OECD" and "Conference" is NOT excluded in ML mode
  const oecdJournal = computeExclusion(
    'Smith, J. (2022). Post-Conference OECD Economic Analysis. Journal of Finance, 12(1), 1-20.',
    undefined,
    entries,
    REASONS,
    mlCfg,
    { category: 'journal_article', confidence: 0.98 },
  )
  assert.equal(oecdJournal.excluded, false)

  // Enabled ML category above threshold -> excluded with localized category reason
  const conf = computeExclusion(
    'Deng, J. (2019). ArcFace. CVPR 2019, pp. 4690-4699.',
    undefined,
    entries,
    REASONS,
    mlCfg,
    { category: 'proceedings_article', confidence: 0.96 },
  )
  assert.deepEqual(conf, {
    excluded: true,
    reason: 'Conference Proceeding',
    kind: 'ml',
    category: 'proceedings_article',
    confidence: 0.96,
  })

  // Dataset category above threshold -> excluded with Dataset reason
  const ds = computeExclusion(
    'Smith, A. (2023). Global Climate Measurements [Dataset]. Zenodo. https://doi.org/10.5281/zenodo.1234567',
    undefined,
    entries,
    REASONS,
    mlCfg,
    { category: 'dataset', confidence: 0.94 },
  )
  assert.deepEqual(ds, {
    excluded: true,
    reason: 'Dataset',
    kind: 'ml',
    category: 'dataset',
    confidence: 0.94,
  })

  // Disabled ML category (thesis: false) -> NOT excluded
  const thesis = computeExclusion(
    'Kaya, M. (2023). Derin Öğrenme [Doktora Tezi]. İTÜ.',
    undefined,
    entries,
    REASONS,
    mlCfg,
    { category: 'thesis', confidence: 0.99 },
  )
  assert.equal(thesis.excluded, false)

  // Below confidence threshold (0.62 < 0.70) -> NOT excluded (safety floor)
  const lowConf = computeExclusion(
    'Ambiguous Citation (2022). Some Work.',
    undefined,
    entries,
    REASONS,
    mlCfg,
    { category: 'book', confidence: 0.62 },
  )
  assert.equal(lowConf.excluded, false)

  // Custom year cutoff (2010)
  const oldPaper = computeExclusion(
    'Smith, J. (2005). Older Study. Nature.',
    undefined,
    entries,
    REASONS,
    mlCfg,
    { category: 'journal_article', confidence: 0.99 },
  )
  assert.equal(oldPaper.excluded, true)
  assert.equal(oldPaper.kind, 'year-before')
  assert.equal(oldPaper.reason, 'Published before 2010')

  // Year cutoff turned OFF -> 2005 paper is allowed
  const noYearCfg = { ...mlCfg, yearBeforeEnabled: false }
  assert.equal(
    computeExclusion(
      'Smith, J. (2005). Older Study. Nature.',
      undefined,
      entries,
      REASONS,
      noYearCfg,
      { category: 'journal_article', confidence: 0.99 },
    ).excluded,
    false,
  )

  // Non-DOI URL uses centrally synced bare domains from exclusionEntries (nature.com passes, blog fails)
  assert.equal(
    computeExclusion(
      'Smith, J. (2022). Study. https://www.nature.com/articles/s41586',
      undefined,
      entries,
      REASONS,
      mlCfg,
      { category: 'journal_article', confidence: 0.99 },
    ).excluded,
    false,
  )
  const blog = computeExclusion(
    'Smith, J. (2022). Study. https://example.org/blog',
    undefined,
    entries,
    REASONS,
    mlCfg,
    { category: 'journal_article', confidence: 0.99 },
  )
  assert.equal(blog.excluded, true)
  assert.equal(blog.kind, 'non-doi-url')

  // Non-DOI URL toggle OFF -> blog URL not excluded by deterministic rule
  const noUrlCfg = { ...mlCfg, nonDoiUrlEnabled: false }
  assert.equal(
    computeExclusion(
      'Smith, J. (2022). Study. https://example.org/blog',
      undefined,
      entries,
      REASONS,
      noUrlCfg,
      { category: 'journal_article', confidence: 0.99 },
    ).excluded,
    false,
  )

  // Per-card click overrides still beat ML and deterministic rules
  assert.equal(
    computeExclusion(
      'Deng, J. (2019). ArcFace. CVPR 2019.',
      true,
      entries,
      REASONS,
      mlCfg,
      { category: 'proceedings_article', confidence: 0.99 },
    ).excluded,
    false,
  )
  const userExcl = computeExclusion(
    'Smith, J. (2023). Normal Paper. Nature.',
    false,
    entries,
    REASONS,
    mlCfg,
    { category: 'journal_article', confidence: 0.99 },
  )
  assert.equal(userExcl.excluded, true)
  assert.equal(userExcl.kind, 'user')
})

test('computeExclusion falls back to legacy Sheet when ML mode is enabled but model is not ready', () => {
  const entries = parseExclusionList('OECD\tDiğer\n@year-before 2001\tPre-2001')
  const fallbackCfg = buildExclusionConfig({ exclusion_mode: 'ml' }, false)

  const r = computeExclusion('OECD (2023). Economic Outlook.', undefined, entries, REASONS, fallbackCfg)
  assert.deepEqual(r, { excluded: true, reason: 'Diğer', kind: 'word' })
})

test('computeExclusion bypasses all automatic rules when exclusion_enabled is false, while preserving manual user overrides', () => {
  const entries = parseExclusionList([
    '@year-before 2001\tPre-2001',
    '@non-doi-url\tNon-DOI link',
    'OECD\tDiğer',
  ].join('\n'))

  const mlOffCfg = buildExclusionConfig({ exclusion_enabled: false, exclusion_mode: 'ml' }, true)
  const sheetOffCfg = buildExclusionConfig({ exclusion_enabled: false, exclusion_mode: 'sheet' }, false)

  // ML category, year-before, and non-DOI URL are all bypassed when disabled
  assert.equal(
    computeExclusion(
      'Deng, J. (1995). ArcFace. https://example.org/blog',
      undefined,
      entries,
      REASONS,
      mlOffCfg,
      { category: 'proceedings_article', confidence: 0.99 },
    ).excluded,
    false,
  )

  // Sheet word, year-before, and non-DOI URL are all bypassed when disabled
  assert.equal(
    computeExclusion(
      'OECD (1995). Economic Outlook. https://example.org/report',
      undefined,
      entries,
      REASONS,
      sheetOffCfg,
    ).excluded,
    false,
  )

  // Manual user exclusion still works when automatic exclusion is off
  assert.deepEqual(
    computeExclusion('Smith, J. (2023). Normal Paper.', false, entries, REASONS, mlOffCfg),
    { excluded: true, reason: REASONS.userDisabled, kind: 'user' },
  )
})

test('getBulkEnableTransition enables all from 0/N when every source is auto-excluded', () => {
  // Regression test: at 0 / 3 with nonMuafCount === 0, clearing overrides
  // would keep enabledCount at 0 (no-op). It must jump directly to enableAll.
  assert.deepEqual(getBulkEnableTransition(0, 3, 0), {
    action: 'enableAll',
    label: 'enableAll',
  })
  assert.deepEqual(getBulkEnableTransition(3, 3, 0), {
    action: 'disableAll',
    label: 'disableAll',
  })
  // Partial manual enable (1 / 3) still advances to enableAll
  assert.deepEqual(getBulkEnableTransition(1, 3, 0), {
    action: 'enableAll',
    label: 'enableAll',
  })
})

test('getBulkEnableTransition cycles 3 states when some sources are auto-excluded', () => {
  // 3 sources total, 2 non-Muaf, 1 auto-excluded: 3 -> 0 -> 2 -> 3
  assert.deepEqual(getBulkEnableTransition(3, 3, 2), {
    action: 'disableAll',
    label: 'disableAll',
  })
  assert.deepEqual(getBulkEnableTransition(0, 3, 2), {
    action: 'clearOverrides',
    label: 'enableNonMuaf',
  })
  assert.deepEqual(getBulkEnableTransition(2, 3, 2), {
    action: 'enableAll',
    label: 'enableAll',
  })
})

test('getBulkEnableTransition uses clearOverrides with enableAll label when no sources are auto-excluded', () => {
  // 3 sources total, 3 non-Muaf: 3 -> 0 -> clearOverrides (3)
  assert.deepEqual(getBulkEnableTransition(3, 3, 3), {
    action: 'disableAll',
    label: 'disableAll',
  })
  assert.deepEqual(getBulkEnableTransition(0, 3, 3), {
    action: 'clearOverrides',
    label: 'enableAll',
  })
  assert.deepEqual(getBulkEnableTransition(1, 3, 3), {
    action: 'enableAll',
    label: 'enableAll',
  })
})
