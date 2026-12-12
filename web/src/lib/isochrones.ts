import type {
  IsoDirection,
  IsoFeature,
  IsoMode,
  IsoRequest,
  IsoResponse,
  LatLon,
  PointBand,
  PointCollection,
} from './api'

export interface IsoOrigin {
  id: string
  lat: number
  lon: number
}

export interface IsoForm {
  origins: IsoOrigin[]
  thresholds: string[]
  date: string
  time: string
  offset: string
  direction: IsoDirection
  traffic: boolean
  mode: IsoMode
  points: PointCollection | null
  pointsName: string | null
}

export interface RunRecord {
  id: string
  key: string
  form: IsoForm
  request: IsoRequest
  response: IsoResponse
  finishedAt: number
  name: string
  visible: boolean
  color: string
}

export const MAX_THRESHOLDS = 8
export const MAX_THRESHOLD_MINUTES = 180
export const MAX_ORIGINS = 10
export const MAX_CELLS = 40
export const MAX_POINTS = 5000
export const MAX_BODY_BYTES = 1024 * 1024
export const MAX_PINNED = 6
export const DEFAULT_THRESHOLDS = ['15', '30', '45', '60']
export const THRESHOLD_PRESETS: { label: string; values: string[] }[] = [
  { label: '15 / 30 / 45 / 60', values: ['15', '30', '45', '60'] },
  { label: '10 / 20 / 30', values: ['10', '20', '30'] },
  { label: '30 / 60 / 90', values: ['30', '60', '90'] },
  { label: '60 / 120 / 180', values: ['60', '120', '180'] },
  { label: '5 min steps to 30', values: ['5', '10', '15', '20', '25', '30'] },
]
export const COMMON_OFFSETS = [
  '-12:00', '-11:00', '-10:00', '-09:00', '-08:00', '-07:00', '-06:00', '-05:00', '-04:00', '-03:00', '-02:00',
  '-01:00', '+00:00', '+01:00', '+02:00', '+03:00', '+04:00', '+05:00', '+05:30', '+06:00', '+07:00', '+08:00',
  '+09:00', '+09:30', '+10:00', '+11:00', '+12:00', '+13:00',
]

export const SERIES_COLORS = [
  'var(--series-1)',
  'var(--series-2)',
  'var(--series-3)',
  'var(--series-4)',
  'var(--series-5)',
  'var(--series-6)',
]

const BAND_RAMP = ['#0f9d58', '#7cb342', '#e6c619', '#f59e0b', '#ea580c', '#dc2626', '#9d174d', '#5b21b6']

let counter = 0
export function uid(prefix = 'id'): string {
  counter += 1
  return `${prefix}-${Date.now().toString(36)}-${counter}-${Math.random().toString(36).slice(2, 6)}`
}

export function originColor(index: number): string {
  return SERIES_COLORS[index] ?? 'var(--series-other)'
}

function pad(n: number): string {
  return String(n).padStart(2, '0')
}

export function localDateString(d: Date): string {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

export function nextWednesday(from = new Date()): string {
  const d = new Date(from.getFullYear(), from.getMonth(), from.getDate())
  const ahead = (3 - d.getDay() + 7) % 7 || 7
  d.setDate(d.getDate() + ahead)
  return localDateString(d)
}

export function browserOffset(at = new Date()): string {
  const minutes = -at.getTimezoneOffset()
  const sign = minutes < 0 ? '-' : '+'
  const abs = Math.abs(minutes)
  return `${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`
}

const OFFSET_RE = /^([+-])(\d{2}):(\d{2})$/

export function offsetMinutes(offset: string): number | null {
  const m = OFFSET_RE.exec(offset.trim())
  if (!m) return null
  const hours = Number(m[2])
  const minutes = Number(m[3])
  if (hours > 14 || minutes > 59) return null
  return (m[1] === '-' ? -1 : 1) * (hours * 60 + minutes)
}

const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/
const TIME_RE = /^(\d{2}):(\d{2})$/

export function departureInstant(form: Pick<IsoForm, 'date' | 'time' | 'offset'>): number | null {
  const d = DATE_RE.exec(form.date)
  const t = TIME_RE.exec(form.time)
  const off = offsetMinutes(form.offset)
  if (!d || !t || off === null) return null
  const y = Number(d[1])
  const mo = Number(d[2])
  const da = Number(d[3])
  const h = Number(t[1])
  const mi = Number(t[2])
  if (mo < 1 || mo > 12 || da < 1 || da > 31 || h > 23 || mi > 59) return null
  const wall = Date.UTC(y, mo - 1, da, h, mi)
  const check = new Date(wall)
  if (check.getUTCMonth() !== mo - 1 || check.getUTCDate() !== da) return null
  return wall - off * 60_000
}

export function departureString(form: Pick<IsoForm, 'date' | 'time' | 'offset'>): string | null {
  if (departureInstant(form) === null) return null
  return `${form.date}T${form.time}:00${form.offset.trim()}`
}

const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']

export function weekdayOf(date: string): string {
  const d = DATE_RE.exec(date)
  if (!d) return ''
  return WEEKDAYS[new Date(Date.UTC(Number(d[1]), Number(d[2]) - 1, Number(d[3]))).getUTCDay()]
}

export function formatUtcInstant(form: Pick<IsoForm, 'date' | 'time' | 'offset'>): string | null {
  const t = departureInstant(form)
  if (t === null) return null
  const d = new Date(t)
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`
}

export function thresholdValues(raw: string[]): number[] {
  const out = new Set<number>()
  for (const r of raw) {
    const n = Number(r.trim())
    if (r.trim() !== '' && Number.isFinite(n) && n > 0 && n <= MAX_THRESHOLD_MINUTES) out.add(n)
  }
  return [...out].sort((a, b) => a - b)
}

export function defaultForm(): IsoForm {
  const date = nextWednesday()
  return {
    origins: [],
    thresholds: [...DEFAULT_THRESHOLDS],
    date,
    time: '08:00',
    offset: browserOffset(new Date(`${date}T12:00:00`)),
    direction: 'outbound',
    traffic: true,
    mode: 'individual',
    points: null,
    pointsName: null,
  }
}

export interface Validation {
  errors: string[]
  warnings: string[]
  request: IsoRequest | null
}

export function buildRequest(form: IsoForm): Validation {
  const errors: string[] = []
  const warnings: string[] = []
  if (form.origins.length === 0) errors.push('Add at least one origin: click the map or enter coordinates.')
  if (form.origins.length > MAX_ORIGINS) errors.push(`At most ${MAX_ORIGINS} origins are supported.`)
  const nonEmpty = form.thresholds.filter((t) => t.trim() !== '')
  const values = thresholdValues(form.thresholds)
  if (values.length === 0) errors.push(`Add at least one threshold above 0 and up to ${MAX_THRESHOLD_MINUTES} minutes.`)
  if (values.length < nonEmpty.length) {
    const dropped = nonEmpty.length - values.length
    warnings.push(
      `${dropped} threshold${dropped === 1 ? ' is' : 's are'} not sent: values must be unique numbers above 0 and up to ${MAX_THRESHOLD_MINUTES}.`,
    )
  }
  if (values.length > MAX_THRESHOLDS) errors.push(`At most ${MAX_THRESHOLDS} thresholds are supported.`)
  if (form.origins.length * values.length > MAX_CELLS) {
    errors.push(`Origins × thresholds is ${form.origins.length * values.length}; the API allows at most ${MAX_CELLS}.`)
  }
  const departure = departureString(form)
  if (departure === null) {
    if (offsetMinutes(form.offset) === null) errors.push('UTC offset must look like -05:00 or +05:30.')
    else errors.push('Enter a valid departure date and time.')
  }
  if (form.origins.length === 1 && form.mode !== 'individual') {
    warnings.push(`With one origin, ${form.mode} gives the same result as individual.`)
  }
  if (errors.length > 0 || departure === null) return { errors, warnings, request: null }
  const request: IsoRequest = {
    origins: form.origins.map((o) => [o.lat, o.lon] as LatLon),
    thresholds: values,
    departure,
    direction: form.direction,
    traffic: form.traffic,
    mode: form.mode,
    profile: 'car',
  }
  if (form.points && form.points.features.length > 0) request.points = form.points
  const bytes = new TextEncoder().encode(JSON.stringify(request)).length
  if (bytes > MAX_BODY_BYTES) {
    return { errors: [`The request is ${(bytes / 1048576).toFixed(1)} MiB; the API accepts at most 1 MiB. Upload fewer points.`], warnings, request: null }
  }
  return { errors, warnings, request }
}

export function requestKey(request: IsoRequest): string {
  return JSON.stringify(request)
}

function hexToRgb(hex: string): [number, number, number] {
  const n = parseInt(hex.slice(1), 16)
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255]
}

function rgbToHex(rgb: number[]): string {
  return `#${rgb.map((v) => Math.round(v).toString(16).padStart(2, '0')).join('')}`
}

export function bandColor(rank: number, count: number): string {
  if (count <= 1) return BAND_RAMP[0]
  const pos = (Math.max(0, Math.min(rank, count - 1)) / (count - 1)) * (BAND_RAMP.length - 1)
  const lo = Math.floor(pos)
  const hi = Math.min(BAND_RAMP.length - 1, lo + 1)
  const t = pos - lo
  const a = hexToRgb(BAND_RAMP[lo])
  const b = hexToRgb(BAND_RAMP[hi])
  return rgbToHex(a.map((v, i) => v + (b[i] - v) * t))
}

export const OUTLINE_DASHES = [undefined, '9 5', '2 5', '10 4 2 4', '16 6', '1 3', '12 3 2 3 2 3', '6 6']

export function recordThresholds(rec: Pick<RunRecord, 'request'>): number[] {
  return [...rec.request.thresholds].sort((a, b) => a - b)
}

export function formatMinutes(m: number): string {
  return Number.isInteger(m) ? `${m}` : m.toFixed(1)
}

const EARTH_RADIUS_M = 6378137

function ringArea(ring: number[][]): number {
  const pts = ring.length > 1 && ring[0][0] === ring[ring.length - 1][0] && ring[0][1] === ring[ring.length - 1][1]
    ? ring.slice(0, -1)
    : ring
  const n = pts.length
  if (n < 3) return 0
  const rad = Math.PI / 180
  let total = 0
  for (let i = 0; i < n; i++) {
    const p1 = pts[i]
    const p2 = pts[(i + 1) % n]
    const p3 = pts[(i + 2) % n]
    total += (p3[0] - p1[0]) * rad * Math.sin(p2[1] * rad)
  }
  return Math.abs((total * EARTH_RADIUS_M * EARTH_RADIUS_M) / 2)
}

function polygonArea(rings: number[][][]): number {
  if (rings.length === 0) return 0
  let area = ringArea(rings[0])
  for (let i = 1; i < rings.length; i++) area -= ringArea(rings[i])
  return Math.max(0, area)
}

export function featureAreaKm2(f: IsoFeature): number {
  const g = f.geometry
  if (!g || !Array.isArray(g.coordinates)) return 0
  if (g.type === 'Polygon') return polygonArea(g.coordinates as number[][][]) / 1e6
  if (g.type === 'MultiPolygon') {
    return (g.coordinates as number[][][][]).reduce((sum, p) => sum + polygonArea(p), 0) / 1e6
  }
  return 0
}

export function formatArea(km2: number | null | undefined): string {
  if (km2 === null || km2 === undefined || !Number.isFinite(km2)) return '–'
  if (km2 >= 1000) return `${Math.round(km2).toLocaleString('en-US')}`
  if (km2 >= 100) return km2.toFixed(0)
  if (km2 >= 10) return km2.toFixed(1)
  return km2.toFixed(2)
}

export function featureLatLons(features: IsoFeature[]): LatLon[] {
  let minLat = Infinity
  let maxLat = -Infinity
  let minLon = Infinity
  let maxLon = -Infinity
  const visit = (c: unknown): void => {
    if (!Array.isArray(c)) return
    if (typeof c[0] === 'number' && typeof c[1] === 'number') {
      if (c[1] < minLat) minLat = c[1]
      if (c[1] > maxLat) maxLat = c[1]
      if (c[0] < minLon) minLon = c[0]
      if (c[0] > maxLon) maxLon = c[0]
      return
    }
    for (const x of c) visit(x)
  }
  for (const f of features) visit(f.geometry?.coordinates)
  if (!Number.isFinite(minLat)) return []
  return [
    [minLat, minLon],
    [maxLat, maxLon],
  ]
}

export interface BandGroup {
  originIndex: number | null
  label: string
}

export function runGroups(rec: RunRecord): BandGroup[] {
  if (rec.request.mode === 'individual') {
    const indexes = new Set<number>(rec.request.origins.map((_, i) => i))
    for (const f of rec.response.features) {
      const i = f.properties?.origin_index
      if (typeof i === 'number') indexes.add(i)
    }
    return [...indexes].sort((a, b) => a - b).map((i) => ({ originIndex: i, label: `Origin ${i + 1}` }))
  }
  return [{ originIndex: null, label: rec.request.mode === 'union' ? 'Union' : 'Intersection' }]
}

export function featureFor(rec: RunRecord, originIndex: number | null, minutes: number): IsoFeature | undefined {
  return rec.response.features.find(
    (f) => (f.properties?.origin_index ?? null) === originIndex && f.properties?.minutes === minutes,
  )
}

export function pointBandsFor(rec: RunRecord, pointIndex: number): PointBand[] {
  return (rec.response.point_bands ?? []).filter((b) => b.point_index === pointIndex)
}

export function bestBand(bands: PointBand[]): number | null | undefined {
  if (bands.length === 0) return undefined
  const hits = bands.map((b) => b.minutes).filter((m): m is number => typeof m === 'number')
  return hits.length > 0 ? Math.min(...hits) : null
}

export function pointName(p: PointCollection['features'][number], index: number): string {
  const props = p.properties ?? {}
  for (const key of ['name', 'title', 'label', 'id']) {
    const v = props[key]
    if (typeof v === 'string' && v.trim()) return v.trim()
    if (typeof v === 'number') return String(v)
  }
  return `Point ${index + 1}`
}

export interface ParsedPoints {
  points: PointCollection | null
  skipped: number
  error: string | null
}

export function parsePointsText(text: string): ParsedPoints {
  let data: unknown
  try {
    data = JSON.parse(text)
  } catch {
    return { points: null, skipped: 0, error: 'This file is not valid JSON.' }
  }
  const rawFeatures: { geometry: unknown; properties: unknown }[] = []
  const root = data as { type?: string; features?: unknown; geometry?: unknown; properties?: unknown }
  if (root && root.type === 'FeatureCollection' && Array.isArray(root.features)) {
    for (const f of root.features as { geometry?: unknown; properties?: unknown }[]) {
      rawFeatures.push({ geometry: f?.geometry, properties: f?.properties })
    }
  } else if (root && root.type === 'Feature') {
    rawFeatures.push({ geometry: root.geometry, properties: root.properties })
  } else if (root && (root.type === 'Point' || root.type === 'MultiPoint')) {
    rawFeatures.push({ geometry: root, properties: null })
  } else {
    return { points: null, skipped: 0, error: 'Expected a GeoJSON FeatureCollection of Point features.' }
  }
  const features: PointCollection['features'] = []
  let skipped = 0
  for (const f of rawFeatures) {
    const g = f.geometry as { type?: string; coordinates?: unknown } | null | undefined
    const props =
      f.properties && typeof f.properties === 'object' && !Array.isArray(f.properties)
        ? (f.properties as Record<string, unknown>)
        : null
    const coords: unknown[] =
      g?.type === 'Point' ? [g.coordinates] : g?.type === 'MultiPoint' && Array.isArray(g.coordinates) ? g.coordinates : []
    if (coords.length === 0) skipped += 1
    for (const c of coords) {
      if (
        Array.isArray(c) &&
        typeof c[0] === 'number' &&
        typeof c[1] === 'number' &&
        Math.abs(c[0]) <= 180 &&
        Math.abs(c[1]) <= 90
      ) {
        features.push({ type: 'Feature', geometry: { type: 'Point', coordinates: [c[0], c[1]] }, properties: props })
      } else skipped += 1
    }
  }
  if (features.length === 0) return { points: null, skipped, error: 'No valid Point features were found in this file.' }
  if (features.length > MAX_POINTS) {
    return { points: null, skipped, error: `This file has ${features.length} points; the limit is ${MAX_POINTS}.` }
  }
  return { points: { type: 'FeatureCollection', features }, skipped, error: null }
}

export function parseCoordinates(text: string): [number, number] | null {
  const parts = text.split(/[\s,;]+/).filter(Boolean)
  if (parts.length !== 2) return null
  const lat = Number(parts[0])
  const lon = Number(parts[1])
  if (!Number.isFinite(lat) || !Number.isFinite(lon) || Math.abs(lat) > 90 || Math.abs(lon) > 180) return null
  return [lat, lon]
}

export function roundCoord(v: number): number {
  return Math.round(v * 1e5) / 1e5
}

export function describeForm(form: IsoForm): string {
  const when = `${weekdayOf(form.date)} ${form.time} UTC${form.offset}`.trim()
  const mode = form.origins.length > 1 ? ` · ${form.mode}` : ''
  return `${when} · ${form.direction} · ${form.traffic ? 'traffic' : 'no traffic'}${mode} · ${form.origins.length} origin${form.origins.length === 1 ? '' : 's'}`
}

export function fileSlug(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60)
}

export function downloadJson(filename: string, data: unknown): void {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/geo+json' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function recordGeoJson(rec: RunRecord): IsoResponse {
  return rec.response
}

export function combinedGeoJson(recs: RunRecord[]): unknown {
  return {
    type: 'FeatureCollection',
    features: recs.flatMap((rec) =>
      rec.response.features.map((f) => ({ ...f, properties: { ...f.properties, run: rec.name, request_departure: rec.request.departure } })),
    ),
    warnings: recs.flatMap((rec) => rec.response.warnings.map((w) => `${rec.name}: ${w}`)),
  }
}

const STORAGE_KEY = 'opennav.isochrones.form'

export function loadForm(): IsoForm {
  const base = defaultForm()
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return base
    const s = JSON.parse(raw) as Partial<IsoForm>
    return {
      ...base,
      origins: Array.isArray(s.origins)
        ? s.origins
            .filter((o) => o && Number.isFinite(o.lat) && Number.isFinite(o.lon))
            .slice(0, MAX_ORIGINS)
            .map((o) => ({ id: uid('o'), lat: o.lat, lon: o.lon }))
        : base.origins,
      thresholds: Array.isArray(s.thresholds) && s.thresholds.length > 0 ? s.thresholds.map(String) : base.thresholds,
      date: typeof s.date === 'string' && DATE_RE.test(s.date) ? s.date : base.date,
      time: typeof s.time === 'string' && TIME_RE.test(s.time) ? s.time : base.time,
      offset: typeof s.offset === 'string' && offsetMinutes(s.offset) !== null ? s.offset : base.offset,
      direction: s.direction === 'inbound' ? 'inbound' : 'outbound',
      traffic: typeof s.traffic === 'boolean' ? s.traffic : base.traffic,
      mode: s.mode === 'union' || s.mode === 'intersection' ? s.mode : 'individual',
    }
  } catch {
    return base
  }
}

export function saveForm(form: IsoForm): void {
  try {
    const { points: _points, pointsName: _name, ...rest } = form
    localStorage.setItem(STORAGE_KEY, JSON.stringify(rest))
  } catch {
    return
  }
}
