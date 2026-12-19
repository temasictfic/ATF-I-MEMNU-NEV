import type { DatabaseConfig } from '../api/types'

/**
 * Compute the display priority rank for each database when Auto-Order is on.
 *
 * Mirrors `backend/services/db_scheduler.py` (`database_priority_key`) for
 * settings-level credentials (API keys, WoS tier, polite-pool email). Per-source
 * runtime signals (DOI presence, arXiv ID fast-path, live 429 park state) are
 * applied by the backend during verification.
 */
export function databaseAutoOrderRank(
  dbId: string,
  apiKeys: Record<string, string> | undefined,
  _politePoolEmail?: string | undefined,
): [number, number] {
  const keys = apiKeys ?? {}
  const hasOpenaireToken = Boolean((keys.openaire ?? '').trim())
  const hasOpenalexKey = Boolean((keys.openalex ?? '').trim())
  const hasWosKey = Boolean((keys.wos ?? '').trim())
  const wosIsInstitutional =
    hasWosKey && (keys.wos_tier ?? '').trim() === 'starter_institutional'
  const hasS2Key = Boolean((keys.semantic_scholar ?? '').trim())
  const hasBaseKey = Boolean((keys.base ?? '').trim())

  // Tier 1: Fast, high-yield, uncapped / high-quota core.
  // OpenAlex is daily-budget metered ($0.10/day anon, $1/day free key) so it
  // stays in Stage 2 (Tier 2 keyed / Tier 3 anonymous) to preserve budget.
  if (dbId === 'crossref') return [1, 0]
  if (dbId === 'openaire' && hasOpenaireToken) return [1, 1]
  if (dbId === 'wos' && wosIsInstitutional) return [1, 2]

  // Tier 2: High-yield keyed databases (first Stage-2 fallbacks)
  if (dbId === 'openalex' && hasOpenalexKey) return [2, 0] // $1/day (~1,000 searches + free DOI)
  if (dbId === 'semantic_scholar' && hasS2Key) {
    return hasOpenaireToken ? [2, 1] : [2, 2]
  }
  if (dbId === 'base' && hasBaseKey) {
    return hasOpenaireToken ? [2, 2] : [2, 1]
  }

  // Tier 3 (quota-protected high-value fallbacks) — run right after Stage-1
  // core misses so scarce quotas aren't burned on easy citations.
  if (dbId === 'wos' && hasWosKey) return [3, 0] // starter_free (50/day)
  if (dbId === 'openalex') return [3, 1] // anonymous ($0.10/day ≈ 100 searches + free DOI)
  if (dbId === 'openaire') return [3, 2] // anonymous (60/hr)
  if (dbId === 'semantic_scholar') return [3, 3] // anonymous shared pool

  // Tier 4: Fast, uncapped free DBs (unique / backup)
  if (dbId === 'europe_pmc') return hasOpenaireToken ? [4, 2] : [4, 0]
  if (dbId === 'trdizin') return hasOpenaireToken ? [4, 0] : [4, 1]
  if (dbId === 'open_library') return hasOpenaireToken ? [4, 1] : [4, 2]

  // Tier 5: High-overlap, multi-request fallback
  if (dbId === 'pubmed') return [5, 0]

  // Tier 6: Conditional (arXiv only fires when source has an arXiv ID/URL)
  if (dbId === 'arxiv') return [6, 0]

  // Tier 7: Requires API key (currently missing — skipped at runtime)
  if (dbId === 'base') return [7, 0]
  if (dbId === 'wos') return [7, 1]

  // Custom / unknown databases stay between Tier 4 and Tier 5
  return [4, 99]
}

/**
 * Return a copy of `databases` sorted by the key-aware auto-order priority.
 * Preserves relative order of any custom/equal-priority entries.
 */
export function sortDatabasesForAutoOrder(
  databases: DatabaseConfig[],
  apiKeys: Record<string, string> | undefined,
  politePoolEmail: string | undefined,
): DatabaseConfig[] {
  return databases
    .map((db, index) => ({
      db,
      index,
      rank: databaseAutoOrderRank(db.id, apiKeys, politePoolEmail),
    }))
    .sort((a, b) => {
      if (a.rank[0] !== b.rank[0]) return a.rank[0] - b.rank[0]
      if (a.rank[1] !== b.rank[1]) return a.rank[1] - b.rank[1]
      return a.index - b.index
    })
    .map(entry => entry.db)
}
