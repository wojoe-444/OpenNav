import { useEffect, useLayoutEffect, useRef } from 'react'
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'

import { useTheme } from '@/lib/theme'
import type { LatLon } from '@/lib/api'

import { cssColor, drawGrid } from './grid'

/** One polyline on the map. Layers draw in array order (last on top). */
export interface MapLine {
  id: string
  geometry: LatLon[]
  color: string
  weight?: number
  opacity?: number
  dash?: string
  tooltip?: string
  onClick?: () => void
}

export interface MapPin {
  id: string
  at: LatLon
  label: string
  color: string
}

/** Shared view between maps (side-by-side mode keeps both in step). */
export interface MapSync {
  view?: { center: L.LatLng; zoom: number; from: string }
  set: (v: { center: L.LatLng; zoom: number; from: string }) => void
}

interface RouteMapProps {
  lines: MapLine[]
  pins?: MapPin[]
  /** Fit to these points when `fitKey` changes (e.g. a new case, or a focused step). */
  fit?: LatLon[]
  fitKey?: string
  sync?: MapSync
  syncId?: string
  basemap?: BasemapId
  className?: string
}

/**
 * Background maps. The default, "offline", is a latitude/longitude grid drawn
 * locally (see grid.ts): no tiles, styles, sprites or fonts are requested, so
 * the viewer works with no network and sends the map view nowhere.
 *
 * The others are opt-in and remote. All are OpenStreetMap data and need no API
 * key: OpenFreeMap (https://openfreemap.org) serves vector tiles with styles
 * drawn by MapLibre GL (loaded on demand, see vectorBasemap.ts); "osm" is
 * OpenStreetMap's own raster tiles
 * (https://operations.osmfoundation.org/policies/tiles/). Add a style here and
 * it shows up in the Layers card.
 */
export const BASEMAPS = {
  offline: { label: 'Offline grid', light: 'offline', dark: 'offline' },
  muted: { label: 'Muted (online)', light: 'https://tiles.openfreemap.org/styles/positron', dark: 'https://tiles.openfreemap.org/styles/dark' },
  detailed: { label: 'Detailed (online)', light: 'https://tiles.openfreemap.org/styles/liberty', dark: 'https://tiles.openfreemap.org/styles/liberty' },
  osm: { label: 'OSM standard (online)', light: 'raster:https://tile.openstreetmap.org/{z}/{x}/{y}.png', dark: 'raster:https://tile.openstreetmap.org/{z}/{x}/{y}.png' },
} as const
export type BasemapId = keyof typeof BASEMAPS
export const DEFAULT_BASEMAP: BasemapId = 'offline'

/** True when a basemap fetches tiles or styles from another host. */
export function isRemoteBasemap(id: BasemapId): boolean {
  return BASEMAPS[id].light !== 'offline'
}

// Dark mode for styles without a dark variant: invert and dim, so routes keep their contrast.
const DARK_FILTER = 'invert(1) hue-rotate(180deg) brightness(0.9) contrast(0.9) saturate(0.4)'

/** Fit without animation: a zoom animation racing the GL layer's start leaves it blank. */
function refit(m: L.Map, b: L.LatLngBounds) {
  if (m.getSize().x > 0 && m.getSize().y > 0) m.fitBounds(b, { padding: [40, 40], maxZoom: 17, animate: false })
}

/**
 * A Leaflet map of route polylines on a basemap (see BASEMAPS; offline grid by
 * default), light or dark with the app theme. Imperative Leaflet inside one component, so pages just pass data.
 */
export function RouteMap({ lines, pins = [], fit, fitKey, sync, syncId = 'map', basemap = DEFAULT_BASEMAP, className }: RouteMapProps) {
  const el = useRef<HTMLDivElement>(null)
  const map = useRef<L.Map | null>(null)
  const tiles = useRef<L.Layer | null>(null)
  const group = useRef<L.LayerGroup | null>(null)
  const grid = useRef<L.LayerGroup | null>(null)
  const basemapRef = useRef(basemap)
  // Last programmatic fit, re-applied when the container resizes (e.g. the
  // first layout after a reload) until the reviewer pans or zooms by hand.
  const lastFit = useRef<L.LatLngBounds | null>(null)
  const userMoved = useRef(false)
  const [theme] = useTheme()
  const syncRef = useRef(sync)
  useLayoutEffect(() => {
    syncRef.current = sync
  })

  useEffect(() => {
    if (!el.current) return
    const m = L.map(el.current, { zoomControl: true, preferCanvas: false })
    m.setView([33.75, -84.39], 10)
    // The offline grid sits under the routes: its own pane, above tiles (200) and below overlays (400).
    m.createPane('grid').style.zIndex = '250'
    grid.current = L.layerGroup().addTo(m)
    group.current = L.layerGroup().addTo(m)
    // A scale bar makes the offline grid readable as distance, and helps on any basemap.
    L.control.scale({ imperial: true, metric: true, position: 'bottomleft' }).addTo(m)
    const regrid = () => {
      if (grid.current && basemapRef.current === 'offline') drawGrid(m, grid.current, 'grid')
    }
    m.on('moveend', () => {
      regrid()
      const s = syncRef.current
      if (s) s.set({ center: m.getCenter(), zoom: m.getZoom(), from: syncId })
    })
    m.on('resize', regrid)
    map.current = m
    const markUser = () => {
      userMoved.current = true
    }
    const node = el.current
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
      tiles.current = null
    }
  }, [syncId])

  useEffect(() => {
    const m = map.current
    if (!m) return
    let cleanup: (() => void) | undefined
    tiles.current?.remove()
    tiles.current = null
    basemapRef.current = basemap
    grid.current?.clearLayers()
    const b = BASEMAPS[basemap]
    const dark = theme === 'dark'
    const url: string = dark ? b.dark : b.light
    // Container color shows wherever no tile is drawn; match the theme for the offline grid.
    m.getContainer().style.background = url === 'offline' ? 'var(--muted)' : ''
    if (url === 'offline') {
      if (grid.current) drawGrid(m, grid.current, 'grid')
    } else if (url.startsWith('raster:')) {
      tiles.current = L.tileLayer(url.slice(7), {
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        maxZoom: 19,
      }).addTo(m)
    } else {
      // MapLibre loads only now, so the offline default never downloads it.
      let cancelled = false
      void import('./vectorBasemap').then(({ addVectorBasemap }) => {
        if (cancelled || map.current !== m) return
        const gl: L.Layer = addVectorBasemap(m, url, () => map.current === m && tiles.current === gl)
        tiles.current = gl
      })
      cleanup = () => {
        cancelled = true
      }
    }
    // A fresh attribution control, so a removed basemap's credit goes with it.
    m.attributionControl?.remove()
    m.attributionControl = L.control.attribution().addTo(m)
    // Invert only when the style has no dark variant of its own.
    const pane = m.getPane('tilePane')
    if (pane) pane.style.filter = dark && b.dark === b.light && url !== 'offline' ? DARK_FILTER : ''
    return cleanup
  }, [theme, basemap])

  useEffect(() => {
    const g = group.current
    if (!g) return
    g.clearLayers()
    for (const ln of lines) {
      if (ln.geometry.length < 2) continue
      const pl = L.polyline(ln.geometry, {
        color: cssColor(ln.color),
        weight: ln.weight ?? 5,
        opacity: ln.opacity ?? 0.9,
        dashArray: ln.dash,
        lineCap: 'round',
        lineJoin: 'round',
      })
      if (ln.tooltip) pl.bindTooltip(ln.tooltip, { sticky: true })
      if (ln.onClick) pl.on('click', ln.onClick)
      pl.addTo(g)
    }
    for (const p of pins) {
      L.circleMarker(p.at, { radius: 7, color: '#fff', weight: 2, fillColor: cssColor(p.color), fillOpacity: 1 })
        .bindTooltip(p.label)
        .addTo(g)
    }
  }, [lines, pins, theme])

  useEffect(() => {
    const m = map.current
    if (!m || !fit || fit.length === 0) return
    lastFit.current = L.latLngBounds(fit)
    userMoved.current = false
    refit(m, lastFit.current)
  }, [fitKey]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const m = map.current
    const v = sync?.view
    if (!m || !v || v.from === syncId) return
    if (m.getCenter().distanceTo(v.center) < 1 && m.getZoom() === v.zoom) return
    m.setView(v.center, v.zoom, { animate: false })
  }, [sync?.view, syncId])

  return <div ref={el} className={className} />
}
