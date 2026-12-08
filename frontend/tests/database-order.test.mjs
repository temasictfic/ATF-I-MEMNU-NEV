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

const { sortDatabasesForAutoOrder } = await import('../src/lib/utils/database-order.ts')

const ALL_DBS = [
  { id: 'crossref', name: 'Crossref', enabled: true },
  { id: 'openalex', name: 'OpenAlex', enabled: true },
  { id: 'openaire', name: 'OpenAIRE', enabled: true },
  { id: 'europe_pmc', name: 'Europe PMC', enabled: true },
  { id: 'arxiv', name: 'arXiv', enabled: true },
  { id: 'pubmed', name: 'PubMed', enabled: true },
  { id: 'semantic_scholar', name: 'Semantic Scholar', enabled: true },
  { id: 'trdizin', name: 'TRDizin', enabled: true },
  { id: 'open_library', name: 'Open Library', enabled: true },
  { id: 'base', name: 'BASE', enabled: false },
  { id: 'wos', name: 'Web of Science', enabled: false },
]

test('sortDatabasesForAutoOrder puts OpenAlex first when keyless and sinks keyless BASE/WoS', () => {
  const ordered = sortDatabasesForAutoOrder(ALL_DBS, {}, '').map(d => d.id)
  assert.deepEqual(ordered, [
    'openalex',
    'crossref',
    'openaire',
    'semantic_scholar',
    'europe_pmc',
    'trdizin',
    'open_library',
    'pubmed',
    'arxiv',
    'base',
    'wos',
  ])
})

test('sortDatabasesForAutoOrder prioritizes Crossref and keyed databases and demotes Europe PMC when OpenAIRE is authenticated', () => {
  const ordered = sortDatabasesForAutoOrder(
    ALL_DBS,
    {
      openaire: 'refresh-tok',
      wos: 'wos-k',
      wos_tier: 'starter_institutional',
      semantic_scholar: 's2-k',
      base: 'base-k',
    },
    'user@example.edu',
  ).map(d => d.id)

  assert.deepEqual(ordered, [
    'crossref',
    'openalex',
    'openaire',
    'wos',
    'semantic_scholar',
    'base',
    'trdizin',
    'open_library',
    'europe_pmc',
    'pubmed',
    'arxiv',
  ])
})

test('sortDatabasesForAutoOrder keeps WoS Free behind keyed S2 and ahead of anonymous OpenAIRE', () => {
  const ordered = sortDatabasesForAutoOrder(
    ALL_DBS,
    {
      wos: 'free-k',
      wos_tier: 'starter_free',
      semantic_scholar: 's2-k',
    },
    '',
  ).map(d => d.id)

  assert.deepEqual(ordered.slice(0, 6), [
    'openalex',
    'crossref',
    'semantic_scholar',
    'wos',
    'openaire',
    'europe_pmc',
  ])
})
