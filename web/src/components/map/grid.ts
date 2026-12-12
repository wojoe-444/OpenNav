import L from 'leaflet'

/**
 * The offline background shared by every map: a latitude/longitude graticule
 * with degree labels, drawn locally with Leaflet vectors. It needs no tiles,
 * styles, sprites or glyphs, so a map using it makes no network requests.
 */

const GRID_STEPS = [0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 30]

/** Read a theme variable, so the grid follows light and dark mode. */
export function cssVar(name: string, fallback: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback
}

/** Resolve "var(--series-1)" to a color Leaflet's renderers accept. */
export function cssColor(c: string): string {
  const m = /^var\((--[\w-]+)\)$/.exec(c)
  return m ? cssVar(m[1], '#888') : c
}

/** Grid spacing in degrees for a view `degPerPx` wide per pixel: roughly one line every ~110 px. */
export function gridStep(degPerPx: number): number {
  const wanted = degPerPx * 110
  return GRID_STEPS.find((s) => s >= wanted) ?? 30
}

function label(at: L.LatLngExpression, text: string, color: string, css: string): L.Marker {
  return L.marker(at, {
    interactive: false,
    keyboard: false,
    icon: L.divIcon({
      className: '',
      iconSize: [0, 0],
      html: `<span style="position:absolute;${css};font:500 10px/1 var(--font-mono, monospace);color:${color};white-space:nowrap">${text}</span>`,
    }),
  })
}

/**
 * Redraw the graticule for the map's current view into `g` (cleared first).
 * Lines go in `pane` (give it a z-index under the data, as lines are re-added
 * on every move); labels go in the marker pane so they stay readable.
 */
export function drawGrid(m: L.Map, g: L.LayerGroup, pane = 'overlayPane') {
  g.clearLayers()
  const size = m.getSize()
  if (size.x === 0 || size.y === 0) return
  const b = m.getBounds()
  const step = gridStep((b.getEast() - b.getWest()) / size.x)
  const line = cssVar('--border', '#cbd5e1')
  const text = cssVar('--muted-foreground', '#64748b')
  const decimals = step >= 1 ? 0 : Math.min(4, Math.ceil(-Math.log10(step)))
  const style = { color: line, weight: 1, opacity: 0.9, interactive: false, pane } as const
  const south = Math.max(-85, b.getSouth())
  const north = Math.min(85, b.getNorth())
  for (let lat = Math.ceil(south / step) * step; lat <= north; lat += step) {
    L.polyline([[lat, b.getWest()], [lat, b.getEast()]], style).addTo(g)
    label([lat, b.getWest()], `${lat.toFixed(decimals)}°`, text, 'left:6px;top:-14px').addTo(g)
  }
  for (let lon = Math.ceil(b.getWest() / step) * step; lon <= b.getEast(); lon += step) {
    L.polyline([[south, lon], [north, lon]], style).addTo(g)
    label([b.getNorth(), lon], `${lon.toFixed(decimals)}°`, text, 'left:4px;top:4px').addTo(g)
  }
}
