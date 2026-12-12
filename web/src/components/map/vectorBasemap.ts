/**
 * MapLibre GL vector basemaps for RouteMap. Loaded with a dynamic import only
 * when a reviewer picks a remote style, so the default offline map never
 * fetches (or even downloads) the MapLibre code.
 */
import type L from 'leaflet'
import { maplibreGL } from '@maplibre/maplibre-gl-leaflet'
import { setWorkerUrl } from 'maplibre-gl'
import 'maplibre-gl/dist/maplibre-gl.css'
import maplibreWorkerUrl from 'maplibre-gl/dist/maplibre-gl-worker.mjs?url'

// Ship MapLibre's worker as its own asset (Vite does not follow the library's own lookup).
setWorkerUrl(maplibreWorkerUrl)

/**
 * Add a vector style to `m`. `stillCurrent` reports whether this layer is still
 * the one the map wants, so a late `load` doesn't touch a replaced basemap.
 */
export function addVectorBasemap(m: L.Map, styleUrl: string, stillCurrent: () => boolean): L.Layer {
  const gl = maplibreGL({ style: styleUrl } as never)
  gl.addTo(m)
  // The GL map can come up blank when it starts during the first layout or a
  // zoom animation; once its style is in, resync it with Leaflet's view.
  gl.getMaplibreMap().once('load', () => {
    if (!stillCurrent()) return
    m.invalidateSize({ animate: false })
    gl.getMaplibreMap().resize()
    ;(gl as unknown as { _update(): void })._update()
  })
  return gl
}
