import { useEffect, useLayoutEffect, useRef } from 'react'
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'

import type { IsoFeature, LatLon } from '@/lib/api'
import { bandColor, OUTLINE_DASHES } from '@/lib/isochrones'
import { useTheme } from '@/lib/theme'

export interface IsoMapRun {
  id: string
  color: string
  style: 'fill' | 'outline'
  stale: boolean
  features: IsoFeature[]
  thresholds: number[]
}

export interface IsoMapOrigin {
  id: string
  at: LatLon
  label: string
  color: string
}

export interface IsoMapPoint {
  id: string
  at: LatLon
  label: string
  fill: string | null
  tooltip: string
}

interface IsochroneMapProps {
  runs: IsoMapRun[]
  origins: IsoMapOrigin[]
  points: IsoMapPoint[]
  addMode: boolean
  online: boolean
  fit?: LatLon[]
  fitKey?: string
  onAdd: (lat: number, lon: number) => void
  onMove: (id: string, lat: number, lon: number) => void
  className?: string
}

const OSM_URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
const DARK_FILTER = 'invert(1) hue-rotate(180deg) brightness(0.9) contrast(0.9) saturate(0.4)'
const GRID_STEPS = [0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 30]

function cssVar(name: string, fallback: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback
}

function cssColor(c: string): string {
  const m = /^var\((--[\w-]+)\)$/.exec(c)
  return m ? cssVar(m[1], '#888') : c
}

function refit(m: L.Map, b: L.LatLngBounds) {
  if (m.getSize().x > 0 && m.getSize().y > 0) m.fitBounds(b, { padding: [48, 48], maxZoom: 15, animate: false })
}

function drawGrid(m: L.Map, g: L.LayerGroup) {
  g.clearLayers()
  const size = m.getSize()
  if (size.x === 0 || size.y === 0) return
  const b = m.getBounds()
  const degPerPx = (b.getEast() - b.getWest()) / size.x
  const wanted = degPerPx * 110
  const step = GRID_STEPS.find((s) => s >= wanted) ?? 30
  const line = cssVar('--border', '#cbd5e1')
  const text = cssVar('--muted-foreground', '#64748b')
  const decimals = step >= 1 ? 0 : Math.min(4, Math.ceil(-Math.log10(step)))
  const style = { color: line, weight: 1, opacity: 0.9, interactive: false } as const
  const south = Math.max(-85, b.getSouth())
  const north = Math.min(85, b.getNorth())
  for (let lat = Math.ceil(south / step) * step; lat <= north; lat += step) {
    L.polyline([[lat, b.getWest()], [lat, b.getEast()]], style).addTo(g)
    L.marker([lat, b.getWest()], {
      interactive: false,
      icon: L.divIcon({
        className: '',
        iconSize: [0, 0],
        html: `<span style="position:absolute;left:6px;top:-14px;font:500 10px/1 var(--font-mono, monospace);color:${text};white-space:nowrap">${lat.toFixed(decimals)}°</span>`,
      }),
    }).addTo(g)
  }
  for (let lon = Math.ceil(b.getWest() / step) * step; lon <= b.getEast(); lon += step) {
    L.polyline([[south, lon], [north, lon]], style).addTo(g)
    L.marker([b.getNorth(), lon], {
      interactive: false,
      icon: L.divIcon({
        className: '',
        iconSize: [0, 0],
        html: `<span style="position:absolute;left:4px;top:4px;font:500 10px/1 var(--font-mono, monospace);color:${text};white-space:nowrap">${lon.toFixed(decimals)}°</span>`,
      }),
    }).addTo(g)
  }
}

function pinIcon(label: string, color: string): L.DivIcon {
  return L.divIcon({
    className: '',
    iconSize: [28, 34],
    iconAnchor: [14, 32],
    html: `<div style="position:relative;width:28px;height:34px;filter:drop-shadow(0 1px 2px rgba(0,0,0,.45))"><svg width="28" height="34" viewBox="0 0 28 34"><path d="M14 33C14 33 2 21 2 13a12 12 0 0 1 24 0c0 8-12 20-12 20z" fill="${color}" stroke="#fff" stroke-width="2"/></svg><span style="position:absolute;left:0;right:0;top:6px;text-align:center;font:700 12px/14px var(--font-sans, sans-serif);color:#fff">${label}</span></div>`,
  })
}

export function IsochroneMap({ runs, origins, points, addMode, online, fit, fitKey, onAdd, onMove, className }: IsochroneMapProps) {
  const el = useRef<HTMLDivElement>(null)
  const map = useRef<L.Map | null>(null)
  const grid = useRef<L.LayerGroup | null>(null)
  const result = useRef<L.LayerGroup | null>(null)
  const pointLayer = useRef<L.LayerGroup | null>(null)
  const originLayer = useRef<L.LayerGroup | null>(null)
  const tiles = useRef<L.TileLayer | null>(null)
  const attribution = useRef<L.Control.Attribution | null>(null)
  const lastFit = useRef<L.LatLngBounds | null>(null)
  const userMoved = useRef(false)
  const [theme] = useTheme()
  const handlers = useRef({ onAdd, onMove, addMode })
  useLayoutEffect(() => {
    handlers.current = { onAdd, onMove, addMode }
  })

  useEffect(() => {
    if (!el.current) return
    const m = L.map(el.current, { zoomControl: true, attributionControl: false, preferCanvas: true, zoomSnap: 0.5, worldCopyJump: false })
    m.setView([33.749, -84.388], 10)
    m.createPane('isochrones').style.zIndex = '420'
    m.createPane('result-points').style.zIndex = '450'
    grid.current = L.layerGroup().addTo(m)
    result.current = L.layerGroup().addTo(m)
    pointLayer.current = L.layerGroup().addTo(m)
    originLayer.current = L.layerGroup().addTo(m)
    L.control.scale({ imperial: true, metric: true, position: 'bottomright' }).addTo(m)
    const regrid = () => {
      if (grid.current) drawGrid(m, grid.current)
    }
    m.on('moveend zoomend resize', regrid)
    m.on('click', (e: L.LeafletMouseEvent) => {
      if (handlers.current.addMode) handlers.current.onAdd(e.latlng.lat, e.latlng.lng)
    })
    map.current = m
    regrid()
    const node = el.current
    const markUser = () => {
      userMoved.current = true
    }
    for (const ev of ['mousedown', 'wheel', 'touchstart', 'keydown'] as const) node.addEventListener(ev, markUser, { passive: true })
    const ro = new ResizeObserver(() => {
      m.invalidateSize({ animate: false })
      if (lastFit.current && !userMoved.current) refit(m, lastFit.current)
    })
    ro.observe(node)
    return () => {
      ro.disconnect()
      for (const ev of ['mousedown', 'wheel', 'touchstart', 'keydown'] as const) node.removeEventListener(ev, markUser)
      m.remove()
      map.current = null
    }
  }, [])

  useEffect(() => {
    const m = map.current
    if (m && grid.current) drawGrid(m, grid.current)
  }, [theme])

  useEffect(() => {
    const m = map.current
    if (!m) return
    tiles.current?.remove()
    tiles.current = null
    attribution.current?.remove()
    attribution.current = null
    const pane = m.getPane('tilePane')
    if (online) {
      tiles.current = L.tileLayer(OSM_URL, {
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        maxZoom: 19,
      }).addTo(m)
      attribution.current = L.control.attribution({ prefix: false }).addTo(m)
      if (pane) pane.style.filter = theme === 'dark' ? DARK_FILTER : ''
    } else if (pane) pane.style.filter = ''
  }, [online, theme])

  useEffect(() => {
    const m = map.current
    if (m) m.getContainer().style.cursor = addMode ? 'crosshair' : ''
  }, [addMode])

  useEffect(() => {
    const g = result.current
    if (!g) return
    g.clearLayers()
    for (const run of runs) {
      const color = cssColor(run.color)
      const sorted = [...run.features].sort((a, b) => b.properties.minutes - a.properties.minutes)
      for (const f of sorted) {
        const rank = Math.max(0, run.thresholds.indexOf(f.properties.minutes))
        const fill = run.style === 'fill'
        const band = bandColor(rank, run.thresholds.length)
        L.geoJSON(f as never, {
          pane: 'isochrones',
          interactive: false,
          style: () =>
            fill
              ? {
                  color: band,
                  weight: 1.5,
                  opacity: run.stale ? 0.4 : 0.95,
                  fillColor: band,
                  fillOpacity: run.stale ? 0.1 : 0.26,
                }
              : {
                  color,
                  weight: 2.5,
                  opacity: run.stale ? 0.5 : 0.95,
                  fill: false,
                  dashArray: OUTLINE_DASHES[rank % OUTLINE_DASHES.length],
                },
        }).addTo(g)
      }
    }
  }, [runs, theme])

  useEffect(() => {
    const g = pointLayer.current
    if (!g) return
    g.clearLayers()
    const empty = cssVar('--card', '#ffffff')
    const neutral = cssVar('--muted-foreground', '#64748b')
    for (const p of points) {
      L.circleMarker(p.at, {
        pane: 'result-points',
        radius: p.fill ? 6 : 5,
        color: p.fill ? '#ffffff' : neutral,
        weight: 2,
        fillColor: p.fill ?? empty,
        fillOpacity: p.fill ? 1 : 0.85,
        bubblingMouseEvents: false,
      })
        .bindTooltip(p.tooltip, { sticky: true })
        .addTo(g)
    }
  }, [points, theme])

  useEffect(() => {
    const g = originLayer.current
    if (!g) return
    g.clearLayers()
    origins.forEach((o, i) => {
      const marker = L.marker(o.at, {
        icon: pinIcon(String(i + 1), cssColor(o.color)),
        draggable: true,
        autoPan: true,
        title: o.label,
        bubblingMouseEvents: false,
        keyboard: true,
      })
      marker.on('dragend', () => {
        const ll = marker.getLatLng()
        handlers.current.onMove(o.id, ll.lat, ll.lng)
      })
      marker.addTo(g)
    })
  }, [origins, theme])

  useEffect(() => {
    const m = map.current
    if (!m || !fit || fit.length === 0) return
    lastFit.current = L.latLngBounds(fit)
    userMoved.current = false
    if (fit.length === 1) {
      m.setView(fit[0], Math.max(m.getZoom(), 11), { animate: false })
      return
    }
    refit(m, lastFit.current)
  }, [fitKey]) // eslint-disable-line react-hooks/exhaustive-deps

  return <div ref={el} className={className} />
}
