import { useState } from 'react'
import { ChevronDown, ListTree } from 'lucide-react'

import { bandColor, formatMinutes, OUTLINE_DASHES, recordThresholds, runGroups } from '@/lib/isochrones'
import { cn } from '@/lib/utils'

import type { ViewRun } from './ResultsSection'

export function Legend({ runs, hasPoints, online }: { runs: ViewRun[]; hasPoints: boolean; online: boolean }) {
  const [open, setOpen] = useState(true)
  const live = runs.find((r) => r.live)
  const pinned = runs.filter((r) => !r.live)
  if (runs.length === 0 && !hasPoints) return null
  const liveThresholds = live ? recordThresholds(live.rec) : []
  return (
    <div className="absolute bottom-8 left-3 z-[500] max-h-[60%] w-60 overflow-y-auto rounded-lg border bg-card/95 text-sm shadow-elevation-2 backdrop-blur">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="flex w-full items-center gap-2 px-3 py-2 font-medium"
      >
        <ListTree className="size-4" />
        Legend
        <ChevronDown className={cn('ml-auto size-4 text-muted-foreground transition-transform', !open && '-rotate-90')} />
      </button>
      {open && (
        <div className="flex flex-col gap-3 border-t px-3 py-2.5">
          {live && (
            <div className={cn('flex flex-col gap-1', live.stale && 'opacity-60')}>
              <div className="text-xs font-medium text-muted-foreground">
                {live.stale ? 'Live result (out of date)' : 'Live result'}
                {live.rec.request.direction === 'inbound' ? ' · inbound' : ''}
              </div>
              <ul className="flex flex-col gap-1">
                {liveThresholds.map((t, i) => (
                  <li key={t} className="flex items-center gap-2 text-xs">
                    <span
                      aria-hidden
                      className="size-3.5 rounded-sm border"
                      style={{ background: `${bandColor(i, liveThresholds.length)}55`, borderColor: bandColor(i, liveThresholds.length) }}
                    />
                    within {formatMinutes(t)} min
                    {!live.rec.response.features.some((f) => f.properties.minutes === t) && <span className="text-muted-foreground">(empty)</span>}
                  </li>
                ))}
              </ul>
              {live.rec.request.mode === 'individual' && runGroups(live.rec).length > 1 && (
                <p className="text-[0.6875rem] text-muted-foreground">Pins numbered per origin; bands overlap.</p>
              )}
            </div>
          )}
          {pinned.length > 0 && (
            <div className="flex flex-col gap-1">
              <div className="text-xs font-medium text-muted-foreground">Pinned (outlines)</div>
              <ul className="flex flex-col gap-1">
                {pinned.map((r) => (
                  <li key={r.rec.id} className="flex items-center gap-2 text-xs">
                    <svg width="28" height="8" aria-hidden className="shrink-0">
                      <line x1="1" y1="4" x2="27" y2="4" stroke={r.color} strokeWidth="2.5" strokeLinecap="round" />
                    </svg>
                    <span className="truncate" title={r.label}>{r.label}</span>
                  </li>
                ))}
              </ul>
              <div className="flex flex-col gap-0.5 pt-1 text-[0.6875rem] text-muted-foreground">
                <span>Line style marks the band, from smallest to largest:</span>
                <span className="flex items-center gap-2">
                  {OUTLINE_DASHES.slice(0, Math.max(2, Math.min(4, Math.max(...pinned.map((p) => recordThresholds(p.rec).length))))).map((d, i) => (
                    <svg key={i} width="30" height="6" aria-hidden>
                      <line x1="1" y1="3" x2="29" y2="3" stroke="currentColor" strokeWidth="2" strokeDasharray={d} />
                    </svg>
                  ))}
                </span>
              </div>
            </div>
          )}
          {hasPoints && (
            <div className="flex flex-col gap-1 text-xs">
              <div className="text-xs font-medium text-muted-foreground">Points</div>
              <span className="flex items-center gap-2">
                <span aria-hidden className="size-3 rounded-full border-2 border-white" style={{ background: bandColor(1, 3) }} />
                coloured by smallest band that covers it
              </span>
              <span className="flex items-center gap-2">
                <span aria-hidden className="size-3 rounded-full border-2 border-muted-foreground bg-card" />
                outside all bands, or no result yet
              </span>
            </div>
          )}
          {!online && <p className="text-[0.6875rem] text-muted-foreground">Offline map: grid lines are latitude and longitude.</p>}
        </div>
      )}
    </div>
  )
}
