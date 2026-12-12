import { useState } from 'react'
import { Crosshair, MapPin, Plus, Trash2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { MAX_ORIGINS, originColor, parseCoordinates, roundCoord, type IsoOrigin } from '@/lib/isochrones'

import { inputClass, Section } from './bits'

function CoordInput({
  value,
  label,
  min,
  max,
  onCommit,
}: {
  value: number
  label: string
  min: number
  max: number
  onCommit: (v: number) => void
}) {
  const [draft, setDraft] = useState<string | null>(null)
  const shown = draft ?? String(value)
  const parsed = Number(shown)
  const invalid = shown.trim() === '' || !Number.isFinite(parsed) || parsed < min || parsed > max
  return (
    <input
      aria-label={label}
      aria-invalid={invalid}
      inputMode="decimal"
      className={`${inputClass} font-mono text-[0.8125rem]`}
      value={shown}
      onChange={(e) => {
        setDraft(e.target.value)
        const n = Number(e.target.value)
        if (e.target.value.trim() !== '' && Number.isFinite(n) && n >= min && n <= max) onCommit(roundCoord(n))
      }}
      onBlur={() => setDraft(null)}
    />
  )
}

export function OriginsSection({
  origins,
  addMode,
  setAddMode,
  onAdd,
  onChange,
  onRemove,
  onClear,
  onLocate,
}: {
  origins: IsoOrigin[]
  addMode: boolean
  setAddMode: (v: boolean) => void
  onAdd: (lat: number, lon: number) => void
  onChange: (id: string, lat: number, lon: number) => void
  onRemove: (id: string) => void
  onClear: () => void
  onLocate: (o: IsoOrigin) => void
}) {
  const [text, setText] = useState('')
  const parsed = parseCoordinates(text)
  const submit = () => {
    if (!parsed) return
    onAdd(parsed[0], parsed[1])
    setText('')
  }
  return (
    <Section
      title="Origins"
      hint={origins.length ? `${origins.length} on the map` : 'none yet'}
      action={
        origins.length > 0 && (
          <Button variant="ghost" size="sm" onClick={onClear}>
            <Trash2 />
            Clear
          </Button>
        )
      }
    >
      <div className="flex items-center gap-2">
        <Button
          variant={addMode ? 'soft' : 'outline'}
          size="sm"
          aria-pressed={addMode}
          disabled={origins.length >= MAX_ORIGINS}
          onClick={() => setAddMode(!addMode)}
        >
          <MapPin />
          {addMode ? 'Click the map to add' : 'Map clicks are off'}
        </Button>
        <span className="text-xs text-muted-foreground">Drag a pin to move it.</span>
      </div>
      <form
        className="flex items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault()
          submit()
        }}
      >
        <input
          aria-label="Add an origin by coordinates"
          placeholder="lat, lon  e.g. 33.749, -84.388"
          className={`${inputClass} font-mono text-[0.8125rem]`}
          value={text}
          aria-invalid={text.trim() !== '' && !parsed}
          onChange={(e) => setText(e.target.value)}
        />
        <Button type="submit" variant="outline" size="icon" disabled={!parsed || origins.length >= MAX_ORIGINS} aria-label="Add origin">
          <Plus />
        </Button>
      </form>
      {origins.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          Turn on map clicks and click where you want to start from, or type coordinates above.
        </p>
      ) : (
        <ul className="flex flex-col gap-2">
          {origins.map((o, i) => (
            <li key={o.id} className="flex items-center gap-2">
              <span
                className="grid size-6 shrink-0 place-items-center rounded-full text-xs font-bold text-white"
                style={{ background: originColor(i) }}
                aria-hidden
              >
                {i + 1}
              </span>
              <CoordInput label={`Origin ${i + 1} latitude`} value={o.lat} min={-90} max={90} onCommit={(v) => onChange(o.id, v, o.lon)} />
              <CoordInput label={`Origin ${i + 1} longitude`} value={o.lon} min={-180} max={180} onCommit={(v) => onChange(o.id, o.lat, v)} />
              <Button variant="ghost" size="icon" className="size-8 shrink-0" aria-label={`Center the map on origin ${i + 1}`} onClick={() => onLocate(o)}>
                <Crosshair />
              </Button>
              <Button variant="ghost" size="icon" className="size-8 shrink-0" aria-label={`Remove origin ${i + 1}`} onClick={() => onRemove(o.id)}>
                <Trash2 />
              </Button>
            </li>
          ))}
        </ul>
      )}
    </Section>
  )
}
