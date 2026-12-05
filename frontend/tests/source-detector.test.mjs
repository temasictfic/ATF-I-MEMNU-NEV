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

const { detectSources } = await import('../src/lib/pdf/source-detector.ts')

function block(text, y, x0 = 60, x1 = 500, height = 14) {
  return { text, bbox: [x0, y, x1, y + height], font_size: 11 }
}

function makePdf(pages, id = 'testpdf1234567890') {
  return {
    id,
    name: 'test.pdf',
    pages: pages.map((blocks, idx) => ({
      page_num: idx,
      width: 600,
      height: 850,
      text_blocks: blocks,
    })),
  }
}

test('detectSources returns empty when no reference section header is found', () => {
  const pdf = makePdf([[block('Introduction', 80), block('Some body paragraph text.', 110)]])
  const res = detectSources(pdf)
  assert.deepEqual(res, { sources: [], numbered: false })
})

test('detectSources splits numbered references, merges continuations, and drops instruction text', () => {
  const pdf = makePdf([[
    block('1. Introduction', 60),
    block('KAYNAKLAR', 120),
    block('Bu bölümde proje önerisinde kullanılan kaynakların listesi verilmelidir.', 145),
    block('[1] Smith, A. (2020). Machine Learning for Citation Analysis.', 180),
    block('Journal of Testing, 12(3), 45-60.', 198),
    block('[2] Yılmaz, B. (2021). İkinci Kaynak Başlığı. Dergi, 5(1), 10-20.', 230),
    block('[3] Kaya, C. (2022). Üçüncü Kaynak. Konferans Bildirisi.', 260),
  ]])

  const res = detectSources(pdf)
  assert.equal(res.numbered, true)
  assert.equal(res.sources.length, 3)
  assert.equal(res.sources[0].ref_number, 1)
  assert.match(res.sources[0].text, /Machine Learning for Citation Analysis.*Journal of Testing/)
  assert.equal(res.sources[1].ref_number, 2)
  assert.match(res.sources[1].text, /Yılmaz, B\./)
  assert.equal(res.sources[2].ref_number, 3)
  assert.equal(res.sources.some(s => /Bu bölümde/.test(s.text)), false)
})

test('detectSources splits unnumbered APA references and tracks multi-page continuations', () => {
  const pdf = makePdf([
    [
      block('References', 100),
      block('Anderson, K. (2019). Deep Learning in Practice.', 140),
      block('Machine Learning Review, 10(2), 100-115.', 158),
      block('Brown, L. & Davis, M. (2020). Spanning Across Pages.', 176),
    ],
    [
      block('EFSA Journal, 8(4): 200-210.', 80),
      block('Clark, R. (2021). Final Academic Entry. Science, 371, 12-15.', 98),
    ],
  ])

  const res = detectSources(pdf)
  assert.equal(res.numbered, false)
  assert.equal(res.sources.length, 3)
  assert.match(res.sources[0].text, /^Anderson, K\./)
  assert.match(res.sources[1].text, /Spanning Across Pages.*EFSA Journal/)
  // Second reference spans page 0 and page 1
  assert.equal(res.sources[1].bboxes?.length, 2)
  assert.equal(res.sources[1].bboxes?.[0].page, 0)
  assert.equal(res.sources[1].bboxes?.[1].page, 1)
  assert.match(res.sources[2].text, /^Clark, R\./)
})

test('detectSources inserts space on font switch after period and de-hyphenates wrapped words', () => {
  const pdf = makePdf([[
    block('References', 100),
    { text: '[1] Smith, A. (2021). Deep learn-', bbox: [60, 140, 260, 154], font_size: 11, font_name: 'Times-Roman' },
    { text: 'ing for analysis.', bbox: [60, 158, 170, 172], font_size: 11, font_name: 'Times-Roman' },
    { text: 'Nature Medicine, 27(3), 412-420.', bbox: [172, 158, 360, 172], font_size: 11, font_name: 'Times-Italic' },
    { text: '[2] Doe, B. (2020). Paper with DOI https://doi.org/10.1038/s41598-', bbox: [60, 190, 420, 204], font_size: 11, font_name: 'Times-Roman' },
    { text: '023-47595-7.', bbox: [60, 208, 160, 222], font_size: 11, font_name: 'Times-Roman' },
  ]])

  const res = detectSources(pdf)
  assert.equal(res.sources.length, 2)
  assert.equal(
    res.sources[0].text,
    '[1] Smith, A. (2021). Deep learning for analysis. Nature Medicine, 27(3), 412-420.'
  )
  // DOI tail hyphen must NOT be stripped
  assert.match(res.sources[1].text, /s41598- 023-47595-7/)
})

test('shouldInsertInlineSpace handles standard word gaps and regular-to-italic period transitions', async () => {
  const { shouldInsertInlineSpace } = await import('../src/lib/pdf/inline-spacing.ts')
  // Standard 0.22em word space (below old 0.30 threshold) now inserts a space
  assert.equal(
    shouldInsertInlineSpace(
      { text: 'Hello', x1: 100, fontHeight: 10, fontName: 'F1' },
      { text: 'World', x0: 102.2, fontHeight: 10, fontName: 'F1' },
    ),
    true,
  )
  // Sub-word kerning split (0.08em) stays glued
  assert.equal(
    shouldInsertInlineSpace(
      { text: 'fi', x1: 100, fontHeight: 10, fontName: 'F1' },
      { text: 'nd', x0: 100.8, fontHeight: 10, fontName: 'F1' },
    ),
    false,
  )
  // Regular->italic transition after period inserts space even for tiny positive gap
  assert.equal(
    shouldInsertInlineSpace(
      { text: 'analysis.', x1: 100, fontHeight: 10, fontName: 'Times-Roman' },
      { text: 'Nature', x0: 100.5, fontHeight: 10, fontName: 'Times-Italic' },
    ),
    true,
  )
})
