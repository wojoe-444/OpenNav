import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Download, Globe, Layers, Loader2, Play, Square, TriangleAlert } from 'lucide-react'

import { IsochroneMap, type IsoMapOrigin, type IsoMapPoint, type IsoMapRun } from '@/components/map/IsochroneMap'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { api, type IsoRequest, type LatLon } from '@/lib/api'
import {
  bandColor,
  bestBand,
  buildRequest,
  combinedGeoJson,
  describeForm,
  downloadJson,
  featureLatLons,
  fileSlug,
  loadForm,
  MAX_ORIGINS,
  MAX_PINNED,
  originColor,
  parsePointsText,
  pointBandsFor,
  pointName,
  recordGeoJson,
  recordThresholds,
  requestKey,
  roundCoord,
  saveForm,
  SERIES_COLORS,
  uid,
  weekdayOf,
  type IsoForm,
  type IsoOrigin,
  type RunRecord,
} from '@/lib/isochrones'
import { cn } from '@/lib/utils'

import { Notice } from './bits'
import { Legend } from './Legend'
import { OriginsSection } from './OriginsSection'
import { CompareTable, PinnedSection, PointsSection, type ViewRun } from './ResultsSection'
import { DepartureSection, OptionsSection, ThresholdsSection } from './SettingsSection'

const ONLINE_KEY = 'opennav.isochrones.online'

function errorMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

function isAbort(e: unknown): boolean {
  return e instanceof DOMException && e.name === 'AbortError'
}

function makeRecord(request: IsoRequest, form: IsoForm, response: RunRecord['response']): RunRecord {
  return {
    id: uid('run'),
    key: requestKey(request),
    form: { ...form, origins: form.origins.map((o) => ({ ...o })), thresholds: [...form.thresholds] },
    request,
    response,
    finishedAt: Date.now(),
    name: describeForm(form),
    visible: true,
    color: SERIES_COLORS[0],
  }
}

function fitFor(rec: RunRecord): LatLon[] {
  const bounds = featureLatLons(rec.response.features)
  return bounds.length > 0 ? bounds : rec.request.origins
}

export default function IsochronesPage() {
  const [form, setForm] = useState<IsoForm>(loadForm)
  const patch = useCallback((p: Partial<IsoForm>) => setForm((f) => ({ ...f, ...p })), [])
  useEffect(() => saveForm(form), [form])

  const [live, setLive] = useState<RunRecord | null>(null)
  const [pinned, setPinned] = useState<RunRecord[]>([])
  const [busy, setBusy] = useState<'run' | 'compare' | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [addMode, setAddMode] = useState(true)
  const [online, setOnlineState] = useState(() => {
    try {
      return localStorage.getItem(ONLINE_KEY) === '1'
    } catch {
      return false
    }
  })
  const [layersOpen, setLayersOpen] = useState(false)
  const [upload, setUpload] = useState<{ skipped: number; error: string | null }>({ skipped: 0, error: null })
  const abort = useRef<AbortController | null>(null)
  const [fit, setFit] = useState<{ points: LatLon[]; key: string }>(() => {
    const initial = loadForm().origins.map((o) => [o.lat, o.lon] as LatLon)
    return { points: initial, key: `initial:${initial.length}` }
  })

  useEffect(() => () => abort.current?.abort(), [])

  const setOnline = (v: boolean) => {
    setOnlineState(v)
    try {
      localStorage.setItem(ONLINE_KEY, v ? '1' : '0')
    } catch {
      return
    }
  }

  const validation = useMemo(() => buildRequest(form), [form])
  const currentKey = useMemo(() => (validation.request ? requestKey(validation.request) : null), [validation.request])
  const stale = live !== null && live.key !== currentKey
  const working = busy !== null

  const refit = useCallback((points: LatLon[]) => {
    if (points.length > 0) setFit({ points, key: uid('fit') })
  }, [])

  const addOrigin = useCallback(
    (lat: number, lon: number) => {
      setForm((f) =>
        f.origins.length >= MAX_ORIGINS
          ? f
          : { ...f, origins: [...f.origins, { id: uid('o'), lat: roundCoord(lat), lon: roundCoord(lon) }] },
      )
    },
    [],
  )
  const moveOrigin = useCallback((id: string, lat: number, lon: number) => {
    setForm((f) => ({
      ...f,
      origins: f.origins.map((o) => (o.id === id ? { ...o, lat: roundCoord(lat), lon: roundCoord(lon) } : o)),
    }))
  }, [])
  const removeOrigin = (id: string) => setForm((f) => ({ ...f, origins: f.origins.filter((o) => o.id !== id) }))
  const locate = (o: IsoOrigin) => refit([[o.lat, o.lon]])

  const run = async () => {
    const request = validation.request
    if (!request || working) return
    abort.current?.abort()
    const ctl = new AbortController()
    abort.current = ctl
    setBusy('run')
    setError(null)
    try {
      const response = await api.isochrones(request, ctl.signal)
      if (ctl.signal.aborted) return
      const rec = makeRecord(request, form, response)
      setLive(rec)
      refit(fitFor(rec))
    } catch (e) {
      if (!ctl.signal.aborted && !isAbort(e)) setError(errorMessage(e))
    } finally {
      if (abort.current === ctl) {
        abort.current = null
        setBusy(null)
      }
    }
  }

  const cancel = () => {
    abort.current?.abort()
  }

  const compareTimes = async () => {
    if (working || pinned.length + 2 > MAX_PINNED) {
      if (pinned.length + 2 > MAX_PINNED) setError(`Comparing two times needs room for two pinned runs; remove some (the limit is ${MAX_PINNED}).`)
      return
    }
    const times = ['08:00', '16:00']
    const forms = times.map((time) => ({ ...form, time }))
    const checks = forms.map((f) => buildRequest(f))
    const bad = checks.find((c) => !c.request)
    if (bad) {
      setError(bad.errors[0] ?? 'The inputs are not valid yet.')
      return
    }
    abort.current?.abort()
    const ctl = new AbortController()
    abort.current = ctl
    setBusy('compare')
    setError(null)
    try {
      const responses = []
      for (const c of checks) responses.push(await api.isochrones(c.request!, ctl.signal))
      if (ctl.signal.aborted) return
      const taken = new Set(pinned.map((p) => p.color))
      const free = SERIES_COLORS.filter((c) => !taken.has(c))
      const recs = responses.map((response, i) => ({
        ...makeRecord(checks[i].request!, forms[i], response),
        name: `${weekdayOf(form.date)} ${times[i]} UTC${form.offset}`,
        color: free[i],
      }))
      setPinned((p) => [...p, ...recs])
      setLive(null)
      refit(recs.flatMap(fitFor))
    } catch (e) {
      if (!ctl.signal.aborted && !isAbort(e)) setError(errorMessage(e))
    } finally {
      if (abort.current === ctl) {
        abort.current = null
        setBusy(null)
      }
    }
  }

  const pinLive = () => {
    if (!live || pinned.length >= MAX_PINNED) return
    const taken = new Set(pinned.map((p) => p.color))
    const color = SERIES_COLORS.find((c) => !taken.has(c)) ?? SERIES_COLORS[0]
    setPinned((p) => [...p, { ...live, id: uid('run'), color, visible: true }])
  }

  const restore = (rec: RunRecord) => {
    setForm({ ...rec.form, origins: rec.form.origins.map((o) => ({ ...o, id: uid('o') })), thresholds: [...rec.form.thresholds] })
    setUpload({ skipped: 0, error: null })
    refit(rec.request.origins)
  }

  const downloadRecord = (rec: RunRecord) => {
    const stamp = rec.request.departure.replace(/[^0-9a-z]+/gi, '')
    downloadJson(`opennav-isochrones-${fileSlug(rec.request.direction)}-${stamp}.geojson`, recordGeoJson(rec))
  }

  const onFile = async (file: File) => {
    const parsed = parsePointsText(await file.text())
    setUpload({ skipped: parsed.skipped, error: parsed.error })
    if (parsed.points) {
      patch({ points: parsed.points, pointsName: file.name })
      refit(parsed.points.features.map((f) => [f.geometry.coordinates[1], f.geometry.coordinates[0]] as LatLon))
    }
  }

  const livePoints = live
  const visiblePinned = useMemo(() => pinned.filter((p) => p.visible), [pinned])

  const viewRuns: ViewRun[] = useMemo(
    () => [
      ...(live ? [{ rec: live, label: 'Live result', color: 'var(--foreground)', live: true, stale }] : []),
      ...visiblePinned.map((rec) => ({ rec, label: rec.name, color: rec.color, live: false, stale: false })),
    ],
    [live, stale, visiblePinned],
  )

  const mapRuns: IsoMapRun[] = useMemo(
    () =>
      viewRuns.map((r) => ({
        id: r.rec.id,
        color: r.color,
        style: r.live ? 'fill' : 'outline',
        stale: r.stale,
        features: r.rec.response.features,
        thresholds: recordThresholds(r.rec),
      })),
    [viewRuns],
  )

  const mapOrigins: IsoMapOrigin[] = useMemo(
    () => form.origins.map((o, i) => ({ id: o.id, at: [o.lat, o.lon] as LatLon, label: `Origin ${i + 1}`, color: originColor(i) })),
    [form.origins],
  )

  const pointSource = livePoints ?? visiblePinned[0] ?? null
  const mapPoints: IsoMapPoint[] = useMemo(() => {
    if (!form.points) return []
    return form.points.features.map((f, i) => {
      const at: LatLon = [f.geometry.coordinates[1], f.geometry.coordinates[0]]
      const name = pointName(f, i)
      if (!pointSource) return { id: `p${i}`, at, label: name, fill: null, tooltip: `${name}\nNo result yet` }
      const thresholds = recordThresholds(pointSource)
      const best = bestBand(pointBandsFor(pointSource, i))
      const sourceStale = pointSource === livePoints && stale
      const detail =
        best === undefined
          ? 'No band returned'
          : best === null
            ? `Outside ${thresholds[thresholds.length - 1]} min`
            : `Within ${best} min`
      const fill = typeof best === 'number' && !sourceStale ? bandColor(Math.max(0, thresholds.indexOf(best)), thresholds.length) : null
      return {
        id: `p${i}`,
        at,
        label: name,
        fill,
        tooltip: `${name}\n${detail}${sourceStale ? ' (result out of date)' : ''}`,
      }
    })
  }, [form.points, pointSource, livePoints, stale])

  const warnings = live ? live.response.warnings : []
  const empties = live
    ? recordThresholds(live).filter((t) => !live.response.features.some((f) => f.properties.minutes === t))
    : []

  const downloadAll = () => {
    const recs = viewRuns.map((r) => ({ ...r.rec, name: r.live ? 'Live result' : r.rec.name }))
    downloadJson('opennav-isochrones-runs.geojson', combinedGeoJson(recs))
  }

  const runLabel = busy === 'run' ? 'Running…' : stale ? 'Run again' : live ? 'Re-run' : 'Run isochrones'

  return (
    <div className="flex h-full min-h-0 flex-col lg:flex-row">
      <div className="relative flex min-h-[22rem] min-w-0 flex-1">
        <IsochroneMap
          className="h-full w-full bg-muted"
          runs={mapRuns}
          origins={mapOrigins}
          points={mapPoints}
          addMode={addMode}
          online={online}
          fit={fit.points}
          fitKey={fit.key}
          onAdd={addOrigin}
          onMove={moveOrigin}
        />

        <div className="pointer-events-none absolute top-3 left-1/2 z-[500] flex max-w-[calc(100%-9rem)] -translate-x-1/2 flex-col items-center gap-2">
          {working && (
            <div className="pointer-events-auto flex items-center gap-2 rounded-full bg-card px-3 py-1.5 text-sm shadow-elevation-2" role="status">
              <Loader2 className="size-4 animate-spin" />
              {busy === 'compare' ? 'Running 08:00 and 16:00…' : live ? 'Updating isochrones…' : 'Computing isochrones (the first run loads the road graph)…'}
              <Button variant="ghost" size="sm" className="h-6 px-2" onClick={cancel}>
                Cancel
              </Button>
            </div>
          )}
          {!working && stale && (
            <div className="pointer-events-auto flex items-center gap-2 rounded-full border border-warning/40 bg-warning-soft px-3 py-1.5 text-sm text-warning-soft-foreground shadow-elevation-2" role="status">
              <TriangleAlert className="size-4" />
              Inputs changed since this result.
              <Button variant="ghost" size="sm" className="h-6 px-2" disabled={!validation.request} onClick={() => void run()}>
                Run again
              </Button>
            </div>
          )}
        </div>

        <div className="absolute top-3 right-3 z-[500] rounded-lg border bg-card/95 text-sm shadow-elevation-2 backdrop-blur">
          <button
            type="button"
            aria-expanded={layersOpen}
            onClick={() => setLayersOpen(!layersOpen)}
            className={cn('flex items-center gap-2 px-3 py-2 font-medium', layersOpen ? 'w-64' : 'w-auto')}
          >
            <Layers className="size-4" />
            Map
          </button>
          {layersOpen && (
            <div className="flex w-64 flex-col gap-2 border-t px-3 py-2.5">
              <div className="flex items-center gap-2">
                <label htmlFor="iso-online" className="flex flex-1 items-center gap-2">
                  <Globe className="size-4 text-muted-foreground" />
                  OpenStreetMap tiles
                </label>
                <Switch id="iso-online" checked={online} onCheckedChange={setOnline} />
              </div>
              <p className="text-xs text-muted-foreground">
                {online
                  ? 'Background tiles load from tile.openstreetmap.org, so your map view is sent to that server.'
                  : 'Off: the map is drawn offline with a latitude/longitude grid and makes no external requests.'}
              </p>
            </div>
          )}
        </div>

        <Legend runs={viewRuns} hasPoints={mapPoints.length > 0} online={online} />
      </div>

      <aside className="flex max-h-[55%] w-full shrink-0 flex-col border-t bg-card lg:max-h-none lg:w-[min(30rem,42vw)] lg:border-t-0 lg:border-l">
        <div className="flex flex-col gap-2 border-b p-4">
          <div className="flex items-center gap-2">
            {working ? (
              <Button className="flex-1" variant="outline" onClick={cancel}>
                <Square />
                Cancel
              </Button>
            ) : (
              <Button className="flex-1" disabled={!validation.request} onClick={() => void run()}>
                <Play />
                {runLabel}
              </Button>
            )}
            <Button
              variant="outline"
              disabled={!live}
              onClick={() => live && downloadRecord(live)}
              title="Download the live result as the GeoJSON the API returned"
            >
              <Download />
              GeoJSON
            </Button>
          </div>
          {validation.errors.length > 0 && (
            <Notice tone="warning" title="Not ready to run">
              <ul className="list-disc pl-4">
                {validation.errors.map((e) => (
                  <li key={e}>{e}</li>
                ))}
              </ul>
            </Notice>
          )}
          {validation.warnings.length > 0 && (
            <Notice tone="info">
              <ul className="list-disc pl-4">
                {validation.warnings.map((w) => (
                  <li key={w}>{w}</li>
                ))}
              </ul>
            </Notice>
          )}
          {error && (
            <Notice tone="error" title="The isochrone request failed" action={<Button variant="ghost" size="sm" onClick={() => setError(null)}>Dismiss</Button>}>
              {error}
            </Notice>
          )}
          {warnings.length > 0 && (
            <Notice tone="warning" title={`${warnings.length} warning${warnings.length === 1 ? '' : 's'} from the engine`}>
              <ul className="list-disc pl-4">
                {warnings.map((w, i) => (
                  <li key={i}>{w}</li>
                ))}
              </ul>
            </Notice>
          )}
          {empties.length > 0 && (
            <Notice tone="info">
              No area is reachable in {empties.join(', ')} min{empties.length === 1 ? '' : ' (each)'} for at least one origin; those bands are empty.
            </Notice>
          )}
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto">
          <OriginsSection
            origins={form.origins}
            addMode={addMode}
            setAddMode={setAddMode}
            onAdd={addOrigin}
            onChange={moveOrigin}
            onRemove={removeOrigin}
            onClear={() => patch({ origins: [] })}
            onLocate={locate}
          />
          <ThresholdsSection form={form} patch={patch} />
          <DepartureSection form={form} patch={patch} onCompareTimes={() => void compareTimes()} busy={working} />
          <OptionsSection form={form} patch={patch} />
          <PointsSection
            points={form.points}
            name={form.pointsName}
            skipped={upload.skipped}
            error={upload.error}
            runs={viewRuns}
            onFile={(f) => void onFile(f)}
            onClear={() => {
              patch({ points: null, pointsName: null })
              setUpload({ skipped: 0, error: null })
            }}
          />
          <PinnedSection
            pinned={pinned}
            hasLive={live !== null}
            onPinLive={pinLive}
            onToggle={(id) => setPinned((p) => p.map((r) => (r.id === id ? { ...r, visible: !r.visible } : r)))}
            onRename={(id, name) => setPinned((p) => p.map((r) => (r.id === id ? { ...r, name } : r)))}
            onRestore={restore}
            onDownload={downloadRecord}
            onRemove={(id) => setPinned((p) => p.filter((r) => r.id !== id))}
            onDownloadAll={downloadAll}
          />
          <CompareTable runs={viewRuns} />
        </div>
      </aside>
    </div>
  )
}
