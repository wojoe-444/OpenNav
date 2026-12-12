import { Plus, X } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { NativeSelect } from '@/components/ui/native-select'
import { Segmented } from '@/components/ui/segmented'
import { Switch } from '@/components/ui/switch'
import type { IsoDirection, IsoMode } from '@/lib/api'
import {
  COMMON_OFFSETS,
  departureInstant,
  formatUtcInstant,
  MAX_THRESHOLDS,
  MAX_THRESHOLD_MINUTES,
  offsetMinutes,
  THRESHOLD_PRESETS,
  weekdayOf,
  bandColor,
  thresholdValues,
  type IsoForm,
} from '@/lib/isochrones'

import { Field, inputClass, Section } from './bits'

const MODE_HINT: Record<IsoMode, string> = {
  individual: 'One set of areas per origin.',
  union: 'Everywhere reachable from any origin.',
  intersection: 'Only where every origin is within the time.',
}

export function ThresholdsSection({ form, patch }: { form: IsoForm; patch: (p: Partial<IsoForm>) => void }) {
  const values = thresholdValues(form.thresholds)
  const set = (next: string[]) => patch({ thresholds: next })
  return (
    <Section title="Time bands" hint="minutes of travel">
      <ul className="flex flex-wrap gap-2">
        {form.thresholds.map((t, i) => {
          const n = Number(t)
          const valid = t.trim() !== '' && Number.isFinite(n) && n > 0 && n <= MAX_THRESHOLD_MINUTES
          const rank = valid ? values.indexOf(n) : -1
          return (
            <li key={i} className="flex items-center gap-1 rounded-md border bg-card py-0.5 pr-0.5 pl-2 shadow-xs">
              <span
                aria-hidden
                className="size-2.5 rounded-full"
                style={{ background: rank >= 0 ? bandColor(rank, values.length) : 'transparent', border: rank >= 0 ? 'none' : '1px dashed var(--muted-foreground)' }}
              />
              <input
                aria-label={`Threshold ${i + 1} in minutes`}
                aria-invalid={!valid}
                inputMode="numeric"
                className="h-7 w-11 bg-transparent text-center text-sm tabular-nums outline-none aria-[invalid=true]:text-destructive"
                value={t}
                onChange={(e) => set(form.thresholds.map((x, j) => (j === i ? e.target.value : x)))}
                onBlur={() => {
                  const clean = form.thresholds.filter((x) => x.trim() !== '')
                  const seen = new Set<string>()
                  const unique = clean.filter((x) => (seen.has(x.trim()) ? false : (seen.add(x.trim()), true)))
                  const sorted = [...unique].sort((a, b) => (Number(a) || 0) - (Number(b) || 0))
                  if (sorted.join() !== form.thresholds.join()) set(sorted)
                }}
              />
              <span className="text-xs text-muted-foreground">min</span>
              <Button variant="ghost" size="icon" className="size-6" aria-label={`Remove threshold ${t || i + 1}`} onClick={() => set(form.thresholds.filter((_, j) => j !== i))}>
                <X className="size-3.5" />
              </Button>
            </li>
          )
        })}
        <li>
          <Button
            variant="outline"
            size="sm"
            disabled={form.thresholds.length >= MAX_THRESHOLDS}
            onClick={() => {
              const last = values[values.length - 1] ?? 0
              set([...form.thresholds, String(last + (values.length > 1 ? last - values[values.length - 2] : 15))])
            }}
          >
            <Plus />
            Add
          </Button>
        </li>
      </ul>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-xs text-muted-foreground">Presets</span>
        {THRESHOLD_PRESETS.map((p) => (
          <Button key={p.label} variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={() => set([...p.values])}>
            {p.label}
          </Button>
        ))}
      </div>
    </Section>
  )
}

export function DepartureSection({
  form,
  patch,
  onCompareTimes,
  busy,
}: {
  form: IsoForm
  patch: (p: Partial<IsoForm>) => void
  onCompareTimes: () => void
  busy: boolean
}) {
  const offsetOk = offsetMinutes(form.offset) !== null
  const utc = formatUtcInstant(form)
  const setTime = (time: string, shiftToWednesday = false) => {
    if (shiftToWednesday && weekdayOf(form.date) !== 'Wed') {
      const [y, m, d] = form.date.split('-').map(Number)
      const base = new Date(Date.UTC(y, m - 1, d))
      const ahead = (3 - base.getUTCDay() + 7) % 7
      base.setUTCDate(base.getUTCDate() + ahead)
      patch({ time, date: base.toISOString().slice(0, 10) })
      return
    }
    patch({ time })
  }
  return (
    <Section title="Departure" hint={`${weekdayOf(form.date)} ${form.time} UTC${form.offset}`}>
      <div className="grid grid-cols-[1fr_7rem_7.5rem] gap-2">
        <Field label="Date" htmlFor="iso-date">
          <input id="iso-date" type="date" className={inputClass} value={form.date} aria-invalid={departureInstant(form) === null && offsetOk} onChange={(e) => patch({ date: e.target.value })} />
        </Field>
        <Field label="Time" htmlFor="iso-time">
          <input id="iso-time" type="time" className={inputClass} value={form.time} onChange={(e) => patch({ time: e.target.value })} />
        </Field>
        <Field label="UTC offset" htmlFor="iso-offset">
          <input
            id="iso-offset"
            list="iso-offsets"
            className={`${inputClass} font-mono`}
            value={form.offset}
            aria-invalid={!offsetOk}
            spellCheck={false}
            onChange={(e) => patch({ offset: e.target.value.trim() })}
          />
          <datalist id="iso-offsets">
            {COMMON_OFFSETS.map((o) => (
              <option key={o} value={o} />
            ))}
          </datalist>
        </Field>
      </div>
      <p className="text-xs text-muted-foreground">
        {utc ? `Sent as ${form.date}T${form.time}:00${form.offset} (${utc}).` : 'Use an offset like -05:00 or +05:30; the offset is always sent explicitly.'}
      </p>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-xs text-muted-foreground">Quick set</span>
        <Button variant="outline" size="sm" className="h-7 px-2 text-xs" onClick={() => setTime('08:00', true)}>
          Wed 08:00
        </Button>
        <Button variant="outline" size="sm" className="h-7 px-2 text-xs" onClick={() => setTime('16:00', true)}>
          Wed 16:00
        </Button>
        <Button
          variant="soft"
          size="sm"
          className="h-7 px-2 text-xs"
          disabled={busy || !utc}
          title="Runs both times with the current origins and options, and pins both results for comparison"
          onClick={onCompareTimes}
        >
          Compare 08:00 vs 16:00
        </Button>
      </div>
    </Section>
  )
}

export function OptionsSection({ form, patch }: { form: IsoForm; patch: (p: Partial<IsoForm>) => void }) {
  return (
    <Section title="Options">
      <Field
        label="Direction"
        hint={form.direction === 'outbound' ? 'Where you can get to from the origins.' : 'Where you can start from and still reach the origins.'}
      >
        <Segmented<IsoDirection>
          aria-label="Direction"
          value={form.direction}
          onChange={(direction) => patch({ direction })}
          options={[
            { value: 'outbound', label: 'Outbound' },
            { value: 'inbound', label: 'Inbound' },
          ]}
        />
      </Field>
      <Field label="Combine origins" hint={MODE_HINT[form.mode]}>
        <Segmented<IsoMode>
          aria-label="Combine origins"
          value={form.mode}
          onChange={(mode) => patch({ mode })}
          options={[
            { value: 'individual', label: 'Individual' },
            { value: 'union', label: 'Union' },
            { value: 'intersection', label: 'Intersection' },
          ]}
        />
      </Field>
      <div className="flex items-center justify-between gap-3">
        <label htmlFor="iso-traffic" className="text-sm">
          <span className="font-medium">Traffic</span>
          <span className="block text-xs text-muted-foreground">
            {form.traffic ? 'Speeds follow the departure time.' : 'Free-flow speeds, ignoring time of day.'}
          </span>
        </label>
        <Switch id="iso-traffic" checked={form.traffic} onCheckedChange={(traffic) => patch({ traffic })} />
      </div>
      <Field label="Travel profile" htmlFor="iso-profile">
        <NativeSelect id="iso-profile" value="car" disabled onChange={() => undefined}>
          <option value="car">Car</option>
        </NativeSelect>
      </Field>
    </Section>
  )
}
