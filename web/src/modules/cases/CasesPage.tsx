import { useMemo, useState } from 'react'
import { ArrowRight, RefreshCw, Search } from 'lucide-react'

import { PageHeader } from '@/components/layout/PageHeader'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { NativeSelect } from '@/components/ui/native-select'
import { Switch } from '@/components/ui/switch'
import { api, type CaseSummary } from '@/lib/api'
import { navigate, withParams } from '@/lib/router'
import { useQuery } from '@/modules/client'

import { ScoreBadge } from '../compare/bits'

type TruthFilter = 'all' | 'with' | 'missing'

/** Case-insensitive match on the case id or either endpoint. */
function matchesSearch(c: CaseSummary, needle: string): boolean {
  if (!needle) return true
  return [c.id, c.origin, c.destination].some((s) => s.toLowerCase().includes(needle))
}

function matchesTruth(c: CaseSummary, filter: TruthFilter): boolean {
  return filter === 'all' || (filter === 'with' ? c.has_truth : !c.has_truth)
}

/** Lowest score first; unscored rows (null/undefined, never 0) last. Array sort is stable, so ties keep API order. */
function byLowestScore(a: CaseSummary, b: CaseSummary): number {
  const sa = a.scores.opennav
  const sb = b.scores.opennav
  if (sa == null && sb == null) return 0
  if (sa == null) return 1
  if (sb == null) return -1
  return sa - sb
}

const fieldClass =
  'h-9 w-full rounded-md border border-input bg-card py-1 pr-3 pl-9 text-sm shadow-xs transition-[color,box-shadow] outline-none placeholder:text-muted-foreground focus-visible:border-primary focus-visible:ring-[3px] focus-visible:ring-ring'

export default function CasesPage() {
  const cases = useQuery('cases', api.cases)
  const [search, setSearch] = useState('')
  const [truth, setTruth] = useState<TruthFilter>('all')
  const [lowestFirst, setLowestFirst] = useState(false)

  const all = cases.data
  const needle = search.trim().toLowerCase()
  const visible = useMemo(() => {
    if (!all) return []
    const rows = all.filter((c) => matchesSearch(c, needle) && matchesTruth(c, truth))
    return lowestFirst ? [...rows].sort(byLowestScore) : rows
  }, [all, needle, truth, lowestFirst])

  const total = all?.length ?? 0
  const reset = () => {
    setSearch('')
    setTruth('all')
  }

  return (
    <div className="flex flex-col gap-6">
      <PageHeader
        eyebrow="Review"
        title="Cases"
        description="Each test case has one official answer (stored locally, never committed) and is re-run on our model when you open it."
        actions={
          <Button variant="outline" size="sm" onClick={() => void cases.refresh()} disabled={cases.fetching}>
            <RefreshCw className={cases.fetching ? 'animate-spin' : undefined} />
            Refresh
          </Button>
        }
      />
      {cases.error && <Card className="p-4 text-sm text-destructive">{cases.error.message}</Card>}
      {total > 0 && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
          <div className="relative min-w-52 flex-1 sm:max-w-sm">
            <Search className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
            <input
              type="search"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search ID or endpoint"
              aria-label="Search by case ID or endpoint"
              className={fieldClass}
            />
          </div>
          <NativeSelect
            aria-label="Official answer filter"
            className="w-44"
            value={truth}
            onChange={(e) => setTruth(e.target.value as TruthFilter)}
          >
            <option value="all">All cases</option>
            <option value="with">With truth</option>
            <option value="missing">Missing truth</option>
          </NativeSelect>
          <label className="flex items-center gap-2 text-sm">
            <Switch checked={lowestFirst} onCheckedChange={setLowestFirst} />
            Lowest score first
          </label>
          <p role="status" className="text-sm text-muted-foreground tabular-nums sm:ml-auto">
            Showing {visible.length} of {total} {total === 1 ? 'case' : 'cases'}
          </p>
        </div>
      )}
      <Card className="gap-0 overflow-hidden py-0">
        <div className="overflow-x-auto">
          <table className="w-full min-w-[40rem] text-sm">
            <thead className="bg-muted/50 text-left text-xs tracking-wide text-muted-foreground uppercase">
              <tr>
                <th className="px-4 py-3 font-medium">Case</th>
                <th className="px-4 py-3 font-medium">Trip</th>
                <th className="px-4 py-3 font-medium">Departure</th>
                <th className="px-4 py-3 font-medium">Official</th>
                <th className="px-4 py-3 font-medium">Score</th>
                <th className="px-4 py-3" />
              </tr>
            </thead>
            <tbody>
              {visible.map((c) => {
                const open = () => navigate(withParams('/compare', { case: c.id }))
                return (
                  <tr
                    key={c.id}
                    tabIndex={0}
                    aria-label={`Open case ${c.id}`}
                    className="cursor-pointer border-t transition-colors outline-none hover:bg-muted/40 focus-visible:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset"
                    onClick={open}
                    onKeyDown={(e) => {
                      if (e.target === e.currentTarget && (e.key === 'Enter' || e.key === ' ')) {
                        e.preventDefault()
                        open()
                      }
                    }}
                  >
                    <td className="px-4 py-3 font-medium">{c.id}</td>
                    <td className="px-4 py-3">
                      <div className="truncate">{c.origin}</div>
                      <div className="truncate text-muted-foreground">to {c.destination}</div>
                    </td>
                    <td className="px-4 py-3 whitespace-nowrap">{c.departure}</td>
                    <td className="px-4 py-3">
                      {c.has_truth ? (
                        <Badge variant="success" title={c.truth_files.join('\n')}>
                          stored ({c.truth_files.length})
                        </Badge>
                      ) : (
                        <Badge variant="warning" title={`opennav case run ${c.id}`}>
                          missing
                        </Badge>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      {c.scores.opennav != null ? (
                        <ScoreBadge total={c.scores.opennav} />
                      ) : (
                        <span className="text-muted-foreground">not run yet</span>
                      )}
                    </td>
                    <td className="px-4 py-3 text-right">
                      <ArrowRight className="ml-auto size-4 text-muted-foreground" />
                    </td>
                  </tr>
                )
              })}
              {all && total === 0 && (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center text-muted-foreground">
                    No cases yet. Add cases/&lt;id&gt;.json to the repo.
                  </td>
                </tr>
              )}
              {total > 0 && visible.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-4 py-8 text-center text-muted-foreground">
                    <p>No cases match these filters.</p>
                    <Button variant="outline" size="sm" className="mt-3" onClick={reset}>
                      Reset filters
                    </Button>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </Card>
    </div>
  )
}
