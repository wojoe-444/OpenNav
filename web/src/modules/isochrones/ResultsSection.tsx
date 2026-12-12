import { Download, Eye, EyeOff, FileUp, Pin, RotateCcw, Trash2, X } from 'lucide-react'
import { useRef } from 'react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  bandColor,
  featureAreaKm2,
  featureFor,
  formatArea,
  formatMinutes,
  MAX_PINNED,
  pointBandsFor,
  pointName,
  recordThresholds,
  runGroups,
  type RunRecord,
} from '@/lib/isochrones'
import type { PointCollection } from '@/lib/api'
import { cn } from '@/lib/utils'

import { inputClass, Section } from './bits'

export interface ViewRun {
  rec: RunRecord
  label: string
  color: string
  live: boolean
  stale: boolean
}

export function CompareTable({ runs }: { runs: ViewRun[] }) {
  const thresholds = [...new Set(runs.flatMap((r) => recordThresholds(r.rec)))].sort((a, b) => a - b)
  if (runs.length === 0) return null
  return (
    <Section title="Area by band" hint="km² within each time">
      <div className="overflow-x-auto rounded-md border">
        <table className="w-full min-w-max text-left text-xs tabular-nums">
          <thead className="bg-muted text-muted-foreground">
            <tr>
              <th className="px-2.5 py-1.5 font-medium">Run</th>
              {thresholds.map((t) => (
                <th key={t} className="px-2.5 py-1.5 text-right font-medium">
                  ≤ {formatMinutes(t)} min
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {runs.flatMap((r) => {
              const groups = runGroups(r.rec)
              const own = recordThresholds(r.rec)
              return groups.map((g, gi) => (
                <tr key={`${r.rec.id}-${g.originIndex}`} className={cn('border-t', r.stale && 'opacity-60')}>
                  <td className="px-2.5 py-1.5">
                    <span className="flex items-center gap-1.5">
                      {gi === 0 ? (
                        <>
                          <span aria-hidden className="size-2.5 shrink-0 rounded-full" style={{ background: r.live ? 'var(--foreground)' : r.color }} />
                          <span className="max-w-40 truncate font-medium" title={r.label}>
                            {r.label}
                          </span>
                        </>
                      ) : (
                        <span className="w-2.5" />
                      )}
                      {(groups.length > 1 || g.originIndex !== null) && <span className="text-muted-foreground">{g.label}</span>}
                      {groups.length === 1 && g.originIndex === null && <span className="text-muted-foreground">{g.label}</span>}
                    </span>
                  </td>
                  {thresholds.map((t) => {
                    if (!own.includes(t)) return <td key={t} className="px-2.5 py-1.5 text-right text-muted-foreground/50">·</td>
                    const f = featureFor(r.rec, g.originIndex, t)
                    return (
                      <td key={t} className="px-2.5 py-1.5 text-right" title={f ? undefined : 'No area reachable in this time'}>
                        {f ? formatArea(featureAreaKm2(f)) : <span className="text-muted-foreground">none</span>}
                      </td>
                    )
                  })}
                </tr>
              ))
            })}
          </tbody>
        </table>
      </div>
    </Section>
  )
}

function Chip({ minutes, label, max, rank, count }: { minutes: number | null | undefined; label?: string; max: number; rank: number; count: number }) {
  const text = minutes === undefined ? '–' : minutes === null ? `> ${formatMinutes(max)}` : `≤ ${formatMinutes(minutes)}`
  return (
    <span
      className="inline-flex items-center gap-1 rounded-full border bg-card px-1.5 py-0.5 text-[0.6875rem] tabular-nums"
      title={minutes === null ? 'Outside every requested band' : minutes === undefined ? 'The API returned no band for this point' : `Inside the ${formatMinutes(minutes)} minute band`}
    >
      <span
        aria-hidden
        className="size-2 rounded-full"
        style={{ background: typeof minutes === 'number' ? bandColor(rank, count) : 'transparent', border: typeof minutes === 'number' ? 'none' : '1px solid var(--muted-foreground)' }}
      />
      {label && <span className="text-muted-foreground">{label}</span>}
      {text}
    </span>
  )
}

const ROW_LIMIT = 200

export function PointsSection({
  points,
  name,
  skipped,
  error,
  runs,
  onFile,
  onClear,
}: {
  points: PointCollection | null
  name: string | null
  skipped: number
  error: string | null
  runs: ViewRun[]
  onFile: (file: File) => void
  onClear: () => void
}) {
  const input = useRef<HTMLInputElement>(null)
  const shown = points ? points.features.slice(0, ROW_LIMIT) : []
  return (
    <Section
      title="Points"
      hint={points ? `${points.features.length} loaded` : 'GeoJSON upload'}
      action={
        points && (
          <Button variant="ghost" size="sm" onClick={onClear}>
            <X />
            Remove
          </Button>
        )
      }
    >
      <div className="flex items-center gap-2">
        <input
          ref={input}
          type="file"
          accept=".geojson,.json,application/geo+json,application/json"
          className="sr-only"
          aria-label="Upload a GeoJSON file of points"
          onChange={(e) => {
            const f = e.target.files?.[0]
            if (f) onFile(f)
            e.target.value = ''
          }}
        />
        <Button variant="outline" size="sm" onClick={() => input.current?.click()}>
          <FileUp />
          {points ? 'Replace file' : 'Upload GeoJSON'}
        </Button>
        {name && <span className="min-w-0 truncate text-xs text-muted-foreground" title={name}>{name}</span>}
      </div>
      {error && <p className="text-sm text-destructive">{error}</p>}
      {skipped > 0 && !error && <p className="text-xs text-muted-foreground">{skipped} feature{skipped === 1 ? '' : 's'} skipped: only Point geometries with valid coordinates are used.</p>}
      {!points && !error && (
        <p className="text-xs text-muted-foreground">
          Upload a FeatureCollection of Point features to see which time band each point falls in, per origin and per pinned run.
        </p>
      )}
      {points && runs.length === 0 && <p className="text-xs text-muted-foreground">Run an isochrone to see band membership for these points.</p>}
      {points && runs.length > 0 && (
        <ul className="flex flex-col divide-y rounded-md border">
          {shown.map((f, i) => (
            <li key={i} className="flex flex-col gap-1 px-2.5 py-2">
              <div className="flex items-baseline justify-between gap-2">
                <span className="min-w-0 truncate text-sm font-medium" title={pointName(f, i)}>
                  {pointName(f, i)}
                </span>
                <span className="shrink-0 font-mono text-[0.6875rem] text-muted-foreground">
                  {f.geometry.coordinates[1].toFixed(4)}, {f.geometry.coordinates[0].toFixed(4)}
                </span>
              </div>
              <div className={cn('flex flex-col gap-1')}>
                {runs.map((r) => {
                  const bands = pointBandsFor(r.rec, i)
                  const groups = runGroups(r.rec)
                  const thresholds = recordThresholds(r.rec)
                  const max = thresholds[thresholds.length - 1]
                  return (
                    <div key={r.rec.id} className={cn('flex flex-wrap items-center gap-1', r.stale && 'opacity-60')}>
                      <span className="flex w-24 shrink-0 items-center gap-1.5 text-[0.6875rem] text-muted-foreground">
                        <span aria-hidden className="size-2 shrink-0 rounded-full" style={{ background: r.live ? 'var(--foreground)' : r.color }} />
                        <span className="truncate" title={r.label}>{r.label}</span>
                      </span>
                      {groups.map((g) => {
                        const entry =
                          bands.find((b) => (b.origin_index ?? null) === g.originIndex) ??
                          (bands.length === 1 && g.originIndex !== null ? bands[0] : undefined)
                        const minutes = entry ? entry.minutes : undefined
                        const rank = typeof minutes === 'number' ? thresholds.indexOf(minutes) : 0
                        return (
                          <Chip
                            key={g.originIndex ?? 'all'}
                            minutes={minutes}
                            max={max}
                            rank={Math.max(0, rank)}
                            count={thresholds.length}
                            label={g.originIndex === null ? undefined : `O${g.originIndex + 1}`}
                          />
                        )
                      })}
                    </div>
                  )
                })}
              </div>
            </li>
          ))}
        </ul>
      )}
      {points && points.features.length > ROW_LIMIT && (
        <p className="text-xs text-muted-foreground">Showing the first {ROW_LIMIT} of {points.features.length}; all are on the map and in the API request.</p>
      )}
    </Section>
  )
}

export function PinnedSection({
  pinned,
  hasLive,
  onPinLive,
  onToggle,
  onRename,
  onRestore,
  onDownload,
  onRemove,
  onDownloadAll,
}: {
  pinned: RunRecord[]
  hasLive: boolean
  onPinLive: () => void
  onToggle: (id: string) => void
  onRename: (id: string, name: string) => void
  onRestore: (rec: RunRecord) => void
  onDownload: (rec: RunRecord) => void
  onRemove: (id: string) => void
  onDownloadAll: () => void
}) {
  return (
    <Section
      title="Compare runs"
      hint={pinned.length ? `${pinned.length} pinned` : 'pin results to compare'}
      action={
        <Button variant="soft" size="sm" disabled={!hasLive || pinned.length >= MAX_PINNED} onClick={onPinLive} title={pinned.length >= MAX_PINNED ? `At most ${MAX_PINNED} pinned runs` : 'Keep this result on the map while you change the inputs'}>
          <Pin />
          Pin result
        </Button>
      }
    >
      {pinned.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          Pin a result, change the origins or the departure time, run again, and the new result is drawn as filled bands over
          the pinned outlines. Each pinned run keeps its own request, warnings and GeoJSON.
        </p>
      ) : (
        <>
          <ul className="flex flex-col gap-2">
            {pinned.map((rec) => (
              <li key={rec.id} className={cn('flex flex-col gap-1.5 rounded-md border bg-card p-2.5', !rec.visible && 'opacity-60')}>
                <div className="flex items-center gap-2">
                  <span aria-hidden className="h-1 w-5 shrink-0 rounded-full" style={{ background: rec.color }} />
                  <input
                    aria-label="Run name"
                    className={`${inputClass} h-8`}
                    value={rec.name}
                    onChange={(e) => onRename(rec.id, e.target.value)}
                  />
                  <Button variant="ghost" size="icon" className="size-8 shrink-0" aria-label={rec.visible ? `Hide ${rec.name}` : `Show ${rec.name}`} aria-pressed={rec.visible} onClick={() => onToggle(rec.id)}>
                    {rec.visible ? <Eye /> : <EyeOff />}
                  </Button>
                </div>
                <p className="text-xs text-muted-foreground">
                  {rec.request.thresholds.join(' / ')} min · {rec.request.origins.length} origin{rec.request.origins.length === 1 ? '' : 's'} · {rec.request.mode} · {rec.request.direction} · {rec.request.traffic ? 'traffic' : 'no traffic'}
                </p>
                <p className="font-mono text-[0.6875rem] text-muted-foreground">{rec.request.departure}</p>
                {rec.response.warnings.length > 0 && (
                  <Badge variant="warning" title={rec.response.warnings.join('\n')}>
                    {rec.response.warnings.length} warning{rec.response.warnings.length === 1 ? '' : 's'}
                  </Badge>
                )}
                <div className="flex items-center gap-1">
                  <Button variant="ghost" size="sm" onClick={() => onRestore(rec)} title="Load this run's origins and settings into the form">
                    <RotateCcw />
                    Edit copy
                  </Button>
                  <Button variant="ghost" size="sm" onClick={() => onDownload(rec)}>
                    <Download />
                    GeoJSON
                  </Button>
                  <Button variant="ghost" size="sm" className="ml-auto" onClick={() => onRemove(rec.id)}>
                    <Trash2 />
                    Remove
                  </Button>
                </div>
              </li>
            ))}
          </ul>
          {pinned.length > 1 && (
            <Button variant="outline" size="sm" className="self-start" onClick={onDownloadAll}>
              <Download />
              Download all visible
            </Button>
          )}
        </>
      )}
    </Section>
  )
}
