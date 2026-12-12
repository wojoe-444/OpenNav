# OpenNav web app

The review UI that `opennav serve` hosts on localhost. It is built like
MonoRail's `apps/command-hub` (wojoe-444/MonoRail) and reuses its UI: React 19,
Vite, TypeScript, Tailwind CSS v4 and shadcn/ui, with MonoRail's drawer, top
bar, color schemes (Settings > Appearance) and module registry.

## Run it

```bash
# terminal 1: the API (and the last built UI) on http://localhost:8765
opennav serve --no-browser

# terminal 2: the UI with hot reload on http://localhost:5173 (proxies /api to 8765)
cd web
npm install
npm run dev
```

`npm run build` type-checks and writes the bundle to `../opennav/viewer/static/`,
which is committed so that running the viewer needs only Python. Rebuild and
commit it with every UI change. `npm run lint` runs oxlint.

`npm run check:offline` (after a build) is the offline regression check: it
serves the built bundle on 127.0.0.1 with a fixture API, opens the comparison
(overlay, side by side, light and dark) and isochrone views in headless
Chrome/Edge with every other host unresolvable, and fails if any request leaves
loopback or a map does not draw. A control run with a remote basemap must be
caught. `--shots <dir>` saves screenshots; `CHROME_PATH` picks the browser;
`OPENNAV_STATIC` points it at another build. `tests/test_viewer_offline.py`
runs it when Node 22+ and a browser are present, plus static checks on the bundle.

## Layout

| Path | What it is |
| --- | --- |
| `src/App.tsx` | Shell: drawer, top bar, the current module's page |
| `src/modules/registry.ts` | Every module, in nav order |
| `src/modules/<id>/` | One module: `index.ts` (its `ModuleDefinition`) and its page |
| `src/modules/compare/panels/` | Tabs of the Official vs modeled page |
| `src/modules/client.ts` | `useQuery`: loads API data, keeps old data while refetching |
| `src/lib/api.ts` | Typed calls to the Python API; shapes mirror `opennav/viewer/compare.py` |
| `src/modules/isochrones/` | The `#/isochrones` page: origins, bands, departure with UTC offset, pinned runs, point upload. Calls `POST /api/isochrones` (see `docs/isochrones.md`) |
| `src/lib/isochrones.ts` | Request building and validation (limits mirror the API), area, band colors, GeoJSON upload parsing and download |
| `src/components/map/IsochroneMap.tsx` | Leaflet map for isochrones: offline lat/lon grid by default, optional OSM tiles (off until switched on), draggable origin pins |
| `src/components/map/RouteMap.tsx` | Leaflet map of polylines and pins. Default basemap is the offline grid; OpenFreeMap vector styles and OSM raster tiles are opt-in (see `BASEMAPS`) |
| `src/components/map/grid.ts` | The offline background shared by both maps: lat/lon graticule with degree labels, themed, no requests |
| `src/components/map/vectorBasemap.ts` | MapLibre GL vector styles, loaded by dynamic import only when a remote style is picked |
| `src/components/ui/`, `layout/`, `theme/`, `src/lib/` | Taken from MonoRail |

## Adding a view

- **A new tab on the compare page:** write a component that takes `PanelProps`
  (the comparison payload, the focused route or step, `zoomTo`) and add it to
  `PANELS` in `src/modules/compare/panels/index.ts`.
- **A new page:** create `src/modules/<id>/index.ts` exporting a
  `ModuleDefinition` (title, icon, path, nav section, lazy page) and add it to
  `src/modules/registry.ts`. The nav and top bar pick it up.
- **New data:** compute it in Python. Add a key to the payload in
  `opennav/viewer/compare.py`, or a new endpoint in `opennav/viewer/server.py`
  (a method on `Api` plus a line in `ROUTES`), then type it in `src/lib/api.ts`.
- **Another model to compare against:** add an entry to `MODELS` in
  `opennav/viewer/compare.py`.

Ground truth stays in the local data dir. Never put official responses in
this folder or in the built bundle.
