/**
 * Typed calls to the local Python API (opennav/viewer/server.py). The shapes
 * mirror opennav/viewer/compare.py; keep the two in step.
 */

export type LatLon = [number, number]

export interface Step {
  instruction: string
  distance_m: number
  distance_mi: number
  duration_s: number
  static_duration_s: number | null
  maneuver: string | null
  road: string | null
  notes: string[]
  geometry: LatLon[]
}

export interface Congestion {
  road: string | null
  level: 'SLOW' | 'TRAFFIC_JAM' | string
  distance_m: number
}

export interface Route {
  summary: string
  duration_s: number
  static_duration_s: number | null
  traffic_delay_s: number | null
  distance_m: number
  distance_mi: number
  labels: string[]
  warnings: string[]
  traffic_note: string | null
  congestion: Congestion[]
  geometry: LatLon[]
  steps: Step[]
}

export interface RouteResult {
  provider: string
  departure: string | null
  origin_resolved: string | null
  destination_resolved: string | null
  fetched_at: string | null
  comparison_note: string | null
  routes: Route[]
}

export interface RouteMatch {
  truth_index: number
  ours_index: number | null
  overlap: number
  duration_err: number | null
  truth_summary: string
  ours_summary: string | null
}

export interface Score {
  total: number
  metrics: Record<string, number>
  details: Record<string, unknown>
  matches: RouteMatch[]
}

export interface Divergence {
  length_m: number
  geometry: LatLon[]
}

export interface CaseDef {
  id: string
  origin: string
  destination: string
  departure: string
  timezone: string
  notes: string
  observed: Record<string, unknown>
}

export interface Comparison {
  case: CaseDef
  model: string
  models: string[]
  official: RouteResult | null
  official_error?: string
  official_file?: string
  modeled?: RouteResult | null
  modeled_error?: string
  modeled_traceback?: string
  model_seconds?: number
  score?: Score
  /** Weight of each top-level metric in the 0-100 total (opennav/scoring.py WEIGHTS). */
  score_weights?: Record<string, number>
  divergence?: { modeled_only: Divergence[]; official_only: Divergence[] }
}

export interface CaseSummary {
  id: string
  origin: string
  destination: string
  departure: string
  has_truth: boolean
  truth_files: string[]
  scores: Record<string, number | null>
}

export interface Health {
  ok: boolean
  data_dir: string
  models: string[]
}

export type IsoDirection = 'outbound' | 'inbound'
export type IsoMode = 'individual' | 'union' | 'intersection'

export interface PointFeature {
  type: 'Feature'
  geometry: { type: 'Point'; coordinates: [number, number] }
  properties: Record<string, unknown> | null
}

export interface PointCollection {
  type: 'FeatureCollection'
  features: PointFeature[]
}

export interface IsoRequest {
  origins: LatLon[]
  thresholds: number[]
  departure: string
  direction: IsoDirection
  traffic: boolean
  mode: IsoMode
  profile: 'car'
  points?: PointCollection
}

export interface IsoFeature {
  type: 'Feature'
  geometry: { type: 'Polygon' | 'MultiPolygon'; coordinates: number[][][] | number[][][][] }
  properties: {
    minutes: number
    origin_index: number | null
    mode?: string
    direction?: string
    departure?: string
    traffic?: boolean
    [key: string]: unknown
  }
}

export interface PointBand {
  point_index: number
  origin_index: number | null
  minutes: number | null
}

export interface IsoResponse {
  type: 'FeatureCollection'
  features: IsoFeature[]
  warnings: string[]
  point_bands: PointBand[] | null
}

async function request<T>(
  method: 'GET' | 'POST',
  path: string,
  opts: { body?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  const res = await fetch(`./api${path}`, {
    method,
    signal: opts.signal,
    ...(opts.body === undefined
      ? {}
      : { body: JSON.stringify(opts.body), headers: { 'Content-Type': 'application/json' } }),
  })
  const text = await res.text()
  let body: unknown
  try {
    body = JSON.parse(text)
  } catch {
    throw new Error(`API ${res.status}: ${text.slice(0, 200) || 'no response (is `opennav serve` running?)'}`)
  }
  if (!res.ok) throw new Error((body as { error?: string }).error ?? `API error ${res.status}`)
  return body as T
}

export const api = {
  health: () => request<Health>('GET', '/health'),
  cases: () => request<CaseSummary[]>('GET', '/cases'),
  compare: (id: string, model = 'opennav') =>
    request<Comparison>('GET', `/cases/${encodeURIComponent(id)}?model=${encodeURIComponent(model)}`),
  rerun: (id: string, model = 'opennav') =>
    request<Comparison>('POST', `/cases/${encodeURIComponent(id)}/rerun?model=${encodeURIComponent(model)}`),
  isochrones: async (body: IsoRequest, signal?: AbortSignal): Promise<IsoResponse> => {
    const raw = await request<Partial<IsoResponse>>('POST', '/isochrones', { body, signal })
    if (raw.type !== 'FeatureCollection' || !Array.isArray(raw.features)) {
      throw new Error('The isochrone API returned something that is not a GeoJSON FeatureCollection.')
    }
    return {
      ...raw,
      type: 'FeatureCollection',
      features: raw.features,
      warnings: Array.isArray(raw.warnings) ? raw.warnings.map(String) : [],
      point_bands: Array.isArray(raw.point_bands) ? raw.point_bands : null,
    }
  },
}
