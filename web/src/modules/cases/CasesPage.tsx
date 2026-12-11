import { useMemo, useState } from 'react'
import { ArrowRight, RefreshCw, Search } from 'lucide-react'

import { PageHeader } from '@/components/layout/PageHeader'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { NativeSelect } from '@/components/ui/native-select'
import { Segmented } from '@/components/ui/segmented'
import { api } from '@/lib/api'
import { navigate, withParams } from '@/lib/router'
import { useQuery } from '@/modules/client'

import { ScoreBadge } from '../compare/bits'
import { filterCases, scoreOf, type CaseSort, type TruthFilter } from './filter'

const TRUTH_OPTIONS: { value: TruthFilter; label: string; title?: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'truth', label: 'With truth', title: 'Cases with a stored official answer' },
  { value: 'missing', label: 'Missing', title: 'Cases missing an official answer' },
]

export default function CasesPage() {
  const cases = useQuery('cases', api.cases)
  const [query, setQuery] = useState('')
  const [truth, setTruth] = useState<TruthFilter>('all')
  const [sort, setSort] = useState<CaseSort>('default')

  const total = cases.data?.length ?? 0
  const visible = useMemo(
    () => (cases.data ? filterCases(cases.data, query, truth, sort) : []),
    [cases.data, query, truth, sort],
  )
  const filtering = query.trim() !== '' || truth !== 'all'
  const reset = () => {
    setQuery('')
    setTruth('all')
    setSort('default')
  }
  const open = (id: string) => navigate(withParams('/compare', { case: id }))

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
        <div className="flex flex-wrap items-center gap-3">
          <label className="relative block min-w-0 flex-1 basis-56">
            <span className="sr-only">Search cases by ID or endpoint</span>
            <Search className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search ID, origin or destination"
              className="h-9 w-full min-w-0 rounded-md border border-input bg-card py-1 pr-3 pl-8 text-sm shadow-xs transition-[color,box-shadow] outline-none placeholder:text-muted-foreground focus-visible:border-primary focus-visible:ring-[3px] focus-visible:ring-ring"
            />
          </label>
          <Segmented
            aria-label="Official answer"
            value={truth}
            onChange={setTruth}
            options={TRUTH_OPTIONS}
            className="max-w-full"
          />
          <label className="flex items-center gap-2 text-sm text-muted-foreground">
            <span className="sr-only sm:not-sr-only">Sort</span>
            <NativeSelect className="w-44" value={sort} onChange={(e) => setSort(e.target.value as CaseSort)}>
              <option value="default">Listed order</option>
              <option value="lowest">Lowest score first</option>
            </NativeSelect>
          </label>
        </div>
      )}
      {total > 0 && (
        <p className="-mt-3 text-sm text-muted-foreground tabular-nums" role="status" aria-live="polite">
          {filtering ? `Showing ${visible.length} of ${total} cases` : `${total} ${total === 1 ? 'case' : 'cases'}`}
        </p>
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
                const score = scoreOf(c)
                return (
                  <tr
                    key={c.id}
                    className="cursor-pointer border-t transition-colors hover:bg-muted/40 focus-within:bg-muted/40"
                    onClick={() => open(c.id)}
                  >
                    <td className="px-4 py-3 font-medium">
                      <a
                        href={`#${withParams('/compare', { case: c.id })}`}
                        className="whitespace-nowrap rounded-sm outline-none focus-visible:ring-[3px] focus-visible:ring-ring"
                        onClick={(e) => e.stopPropagation()}
                      >
                        {c.id}
                      </a>
                    </td>
                    <td className="max-w-64 px-4 py-3">
                      <div className="truncate" title={c.origin}>
                        {c.origin}
                      </div>
                      <div className="truncate text-muted-foreground" title={c.destination}>
                        to {c.destination}
                      </div>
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
                      {score != null ? (
                        <ScoreBadge total={score} />
                      ) : (
                        <span className="text-muted-foreground">not run yet</span>
                      )}
                    </td>
                    <td className="px-4 py-3 text-right">
                      <ArrowRight aria-hidden className="ml-auto size-4 text-muted-foreground" />
                    </td>
                  </tr>
                )
              })}
              {total === 0 && cases.data && (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center text-muted-foreground">
                    No cases yet. Add cases/&lt;id&gt;.json to the repo.
                  </td>
                </tr>
              )}
              {total > 0 && visible.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-4 py-8 text-center">
                    <p className="text-muted-foreground">No cases match these filters.</p>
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
