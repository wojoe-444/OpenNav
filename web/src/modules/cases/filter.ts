import type { CaseSummary } from '@/lib/api'

export type TruthFilter = 'all' | 'truth' | 'missing'
export type CaseSort = 'default' | 'lowest'

/** A cached score. Zero is a real score; only null/undefined means "not run yet". */
export function scoreOf(c: CaseSummary): number | null {
  return c.scores.opennav ?? null
}

/**
 * Case-insensitive match of `query` against the case id, origin and destination.
 * Filters by official-answer presence, then optionally sorts lowest score first
 * (unscored rows last, listed order kept among ties).
 */
export function filterCases(cases: CaseSummary[], query: string, truth: TruthFilter, sort: CaseSort): CaseSummary[] {
  const q = query.trim().toLowerCase()
  const rows = cases.filter((c) => {
    if (truth === 'truth' && !c.has_truth) return false
    if (truth === 'missing' && c.has_truth) return false
    if (!q) return true
    return [c.id, c.origin, c.destination].some((s) => s.toLowerCase().includes(q))
  })
  if (sort === 'lowest') {
    // Array.prototype.sort is stable, so equal scores keep their listed order.
    rows.sort((a, b) => {
      const sa = scoreOf(a)
      const sb = scoreOf(b)
      if (sa == null || sb == null) return sa == null ? (sb == null ? 0 : 1) : -1
      return sa - sb
    })
  }
  return rows
}
