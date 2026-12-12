# OpenNav

Open source routing and traffic analysis. The first building block is a route
lookup tool: give it an origin, a destination and a departure day/time, and it
returns what a maps app shows for that trip:

- total duration (with traffic) and distance
- the main roads used ("via I-75 S and I-85 S")
- a traffic note (delay vs free flow, where the slowdowns are, what the route avoids)
- warnings, such as restricted or private roads
- step-by-step directions with time and distance per step
- alternate routes
- route geometry (encoded polyline, GeoJSON, or an HTML map)

The interactive HTML map draws routes and directions over a grid without
requesting street tiles or remote scripts. In a trusted notebook, display a
`RouteResult` with `opennav.render.show_map(result)` after importing
`opennav.render`. If the frontend blocks scripted frames, save the map with
`opennav.render.show_map(result).save("route.html")` and open it locally.

## Try OpenNav in Jupyter

From the repository root, install the package and launch the
[quickstart notebook](examples/quickstart.ipynb).

```bash
python -m pip install -e . jupyterlab
python -m jupyter lab examples/quickstart.ipynb
```

Run all cells to compare routes across a fictional town, display an interactive
map with `trip.map()`, and see how departure time changes the estimated drive.
After installation the example runs offline without a map download or API key.
See the [Python guide](docs/python.md) for routing on real roads.
To route with your own traffic observations, time costs or road closures without changing the
shared model, see [private traffic overlays](docs/private-traffic.md).

## OpenNav engine (our own router)

OpenNav is our own routing engine (the default `--provider`), built to match Google's answers
as closely as possible using only open data:

- **Road data:** OpenStreetMap, via the Overture Maps transportation layer
  (GeoParquet on a public S3 bucket, ODbL). We read only the Parquet row groups
  that cover the region, over plain HTTPS, so no OSM mirror or Overpass access is
  needed. `opennav data build --region atlanta` downloads ~450 MB once and builds
  a ~1M-edge graph in under a minute.
- **Graph:** one-ways, car access rules (private / destination-only roads are
  allowed but flagged), turn restrictions, speed limits, route refs (I-285,
  US-41) and exit signs ("I-85 S toward Columbus").
- **Routing:** edge-based Dijkstra on the turn graph (exact turn costs and
  restrictions), via-node alternatives (as in OSRM) filtered for stretch,
  overlap and local optimality.
- **Cost model** (`engine/profile.py`): time at the speed limit x factor per road
  group, per-km arterial delay, turn and intersection delays, and a time-of-day
  traffic model (rush-hour peaks, metro density, inbound/outbound tidal flow).
  Parameters are fitted to ground truth by `opennav calibrate` (map-matches each
  Google route onto our graph and fits per-step free-flow times, then traffic).
- **Guidance:** Google-style steps ("Turn right onto US-41 S/Cobb Pkwy",
  "Merge onto I-285 W", "Take the exit for I-85 N toward Airport Domestic"),
  road summary with Google's disambiguation of alternates, highway and
  restricted-road warnings.

```bash
opennav data build --region atlanta     # one time, data goes to the local data dir
opennav route "33.8976,-84.4945" "33.6392,-84.4430" --depart "wed 08:00"   # local, offline
opennav score -v                        # compare with every stored Google response
opennav calibrate                       # refit engine/params.json to all stored cases
opennav evaluate --split splits/atlanta-corridor-holdout.json   # does a fit generalize? (never saves)
```

## Offline by default

Routing, geocoding, sweeps, batch, isochrones, scoring and the viewer's model all run on local
data only. To fetch road data, use `opennav region download NAME` or
`opennav data build --region NAME` (~450 MB for Atlanta). Add `--addresses` for
local geocoding. Use `opennav region update NAME` to refresh an installation.
Routing stops with setup instructions when data is missing. CI checks this on every change: it
runs the installed wheel's workflows with egress blocked and fails on any outbound connection
or DNS lookup. See [docs/offline-verification.md](docs/offline-verification.md) for what is
covered and for the explicit network exceptions.

```text
$ opennav route 33.8976,-84.4945 33.6392,-84.4430 --depart "wed 08:00"
error: the road graph for region 'atlanta' has not been built and its road data is not in
<data dir>/regions/atlanta; run `opennav data build --region atlanta` once (a one-time ~450 MB
download from Overture Maps). Routing never downloads data on its own.

$ opennav route "100 Example St, Atlanta, GA 30303" 33.6392,-84.4430
error: cannot geocode '100 Example St, Atlanta, GA 30303': no local address data (run
`opennav data build --region atlanta --addresses` once to download address points; geocoding
never goes online), or pass 'lat,lon' instead
```

- **Geocoding is private.** `opennav.geocode` looks addresses up in the local Overture address
  file only; the text you route never leaves the machine with the default provider.
- **Online providers are developer tools.** `--provider google` (the paid Routes API, used to
  capture ground truth) and `--provider osrm` (an OSRM HTTP server) send the origin and
  destination out, so they are used only when named, and `opennav route` prints where the
  request goes before making it. `opennav case run` replays stored Google responses by default.
  Fetching or refreshing requires an explicit provider, even with a configured key.
- A graph older than `engine/graph.py` is still rebuilt automatically from the local segments
  file (no network). If the segments file is gone too, the same build error is raised.
- **Managing installed data (#69):** `opennav region list | inspect | download | update | remove`
  (and `nav.installed_regions()`, `nav.inspect()`, `nav.download()`, `nav.update()`,
  `nav.remove()`) show each region's coverage, Overture release and size. They install the
  optional address points and replace data atomically, keeping the old copy if anything
  fails. Only `download` and `update` use the network. See [docs/regions.md](docs/regions.md).

**Breaking changes (#61):**

- `opennav route` defaults to `--provider opennav` (was `google`). Pass `--provider google`
  for the previous behaviour.
- `Engine.load(region)` (and so `OpenNavProvider`, `opennav sweep`, `opennav score`,
  `opennav calibrate`, `opennav evaluate` and the viewer's model) no longer downloads a missing
  region; it raises `opennav.engine.RegionNotBuiltError` (a `FileNotFoundError`).
  `ensure_region(name)` downloads only with `download=True`.
- A failed address lookup with no local address data now says so and names the
  `--addresses` build command, instead of the generic "could not geocode".

## Corridor holdout: `opennav evaluate`

`opennav calibrate` fits and scores on the same cases, so it cannot tell you whether a fit
generalizes. `opennav evaluate --split PATH` keeps whole corridors (both directions, every
departure time) out of the fit and measures them before and after:

```json
{"version": 1, "train": ["capitol-to-ponce-wed-0800", "..."], "holdout": ["decatur-to-lenox-wed-0800", "..."]}
```

`splits/atlanta-corridor-holdout.json` is a worked example. Before anything is fitted the split
is rejected if a list is empty, has duplicate or unknown ids, the two lists overlap, or a train
case shares its endpoints with a holdout case (same places in either direction, any time: reversed
endpoint leakage). Each side must also have at least one case with a usable stored Google response.
The fit then uses the training ids only, on a private copy of the engine with `save=False`; the
same held-out ids are scored with the shipped parameters and again with the fitted ones. The
report gives the case counts and the score and ETA MAE deltas (negative ETA MAE delta = better on
unseen corridors). `opennav/engine/params.json` is never written, and neither is a score report.

## Visual review: `opennav serve`

```bash
opennav serve                 # http://localhost:8765 (or the next free port), opens a browser tab
opennav serve --warm smyrna-to-atl --port 9000 --no-browser
```

A local web app for comparing the official (Google) answer with our model,
case by case. The **Official vs modeled** page draws both answers and their
alternates on one map (or on two synced maps side by side), marks where the
recommended paths split, and has tabs for the numbers (time, free-flow time,
distance, roads, warnings, traffic notes), every route and how they pair up,
the turn-by-turn steps in two columns (click a step to see it on the map),
and the score metric by metric. **Re-run model** recomputes our side after an
engine or params change. The URL keeps the page state
(`#/compare?case=smyrna-to-atl&tab=steps&map=split`).

It binds to 127.0.0.1 only and reads ground truth from the local data dir, so
nothing leaves the machine. The maps are offline by default too: both the
comparison and isochrone views draw on a locally rendered latitude/longitude
grid with a scale bar, and the bundled fonts are local files, so the browser
makes no requests beyond 127.0.0.1. Street basemaps (OpenFreeMap vector styles
or OpenStreetMap tiles) are opt-in under **Layers** / **Map** and are marked
"online", since they send the map view to those servers. Reloading the viewer always resets both maps to offline mode. Only Python is needed to run it: the built web app
ships in `opennav/viewer/static/`. The source is the React app in `web/`
(see [web/README.md](web/README.md)); it is structured like
[MonoRail](https://github.com/wojoe-444/MonoRail) and adding a view is a new
module or panel.

### Scoring against ground truth

`opennav score` runs our engine on every case that has a stored Google response
(same endpoints and departure time) and scores 0-100 on: path overlap with
Google's route, duration with traffic, free-flow duration, distance, road
summary, steps (roads named, maneuvers, count), warnings, alternates found, and
route ranking. Reports go to `<data dir>/reports/`. To add a test case, add
`cases/<id>.json` and run `opennav case run <id> --provider google` once to store Google's answer
locally.

To compare two saved reports (for example before and after an engine change),
without loading the engine or calling any provider:

```bash
opennav score-diff <data dir>/reports/score__20261110T120000Z.json <data dir>/reports/score__20261111T120000Z.json
opennav score-diff before.json after.json --format json
```

Only case ids in both reports are compared (the shared count, both means and the
signed total and per-metric changes are shown), worst total regression first with
ties broken by id. Cases only in one report are listed as added or removed. A
metric missing on either side is reported as unavailable, never as zero. Exit
status is 2 for a malformed report or when no case ids are shared.

A stored response is replayed at the time it was requested for, not at the
replayer's clock: its explicit departure if it has one, otherwise (a "now" trip)
its `fetched_at` UTC timestamp converted to the case timezone. Legacy records with
neither are skipped with a message naming the file (use `--refresh` to refetch);
stored files are never modified.

Alternates are matched **one-to-one**: Google's routes are paired with ours by a
deterministic maximum-total-overlap assignment (pairs under 0.5 overlap are not
eligible, rows may stay unmatched; exact ties go to the lower index). A modeled
route earns credit for at most one official route, so a missing alternative scores
0 instead of borrowing the best route. The alternates metric is the mean credited
overlap over Google's routes, and ranking is computed from these unique matches.
Each match also records `best_overlap` / `best_index` (the most-overlapping modeled
route regardless of the assignment) as a diagnostic; unmatched rows have
`ours_index` null and `overlap` 0. Scores for cases with alternates can therefore
drop compared with earlier reports.

Geocoding: the scorer uses Google's resolved endpoints so routing is measured
on its own. `opennav/geocode.py` covers addresses present in Overture's
address points (City of Atlanta yes, most of Cobb County not yet).

## Design

```
opennav/
  models.py          provider-neutral types: RouteRequest, Route, Step, RouteResult
  providers/
    base.py          RoutingProvider: fetch_raw() (network) + parse() (pure)
    google_routes.py Google Routes API, used as ground truth while piloting
    osrm.py          OSRM (OpenStreetMap), needs an OSRM server
    opennav_local.py our own engine as a provider
  engine/            graph builder, cost/traffic model, search, guidance, map matching
  data/              Overture download over HTTPS, region registry
  scoring.py         metrics vs ground truth; bench.py runs all cases
  calibrate.py       fits engine/params.json to ground truth
  holdout.py         `opennav evaluate`: fit on train ids, score held-out corridors
  traffic.py         congestion by road, per-step delay estimates, route comparison notes
  cases.py           named test cases + stored provider responses + reference checks
  render.py          text panel, GeoJSON, offline SVG map and notebook display
  viewer/            `opennav serve`: comparison payloads, local HTTP + JSON API, built web app
  cli.py             `opennav` command
web/                 React review app (Vite, Tailwind, shadcn/ui), builds into opennav/viewer/static
cases/               test case definitions (committed)
splits/              versioned train/holdout case-id lists for `opennav evaluate`
```

Every backend maps its answer into the same model, so adding Valhalla,
GraphHopper or our own traffic model means writing one provider class.
Fetching and parsing are separate: a paid API is called once per test case,
the raw response is saved locally, and later runs re-parse it.

Raw provider responses are **never committed**. They live in your app data
folder, under `ground_truth/<case_id>/`:

| OS      | Default location                                  |
|---------|---------------------------------------------------|
| Windows | `%APPDATA%\opennav\ground_truth`                  |
| macOS   | `~/Library/Application Support/opennav/ground_truth` |
| Linux   | `~/.local/share/opennav/ground_truth`             |

Set `OPENNAV_DATA_DIR` to use a different folder (for example a separate
private repo).

## Usage

Install a prebuilt wheel (`opennav-*.whl` from the `opennav-dist` artifact of the Wheels workflow;
no Rust needed, works air-gapped). It contains the package, its data, the CLI and the Rust
extension `opennav.accel`. See [docs/packaging.md](docs/packaging.md) for platforms, offline
installation, source builds and limitations. For development, from a checkout:

```bash
pip install -e '.[dev]'                 # compiles the Rust extension if Rust is installed
                                        # (OPENNAV_NATIVE=off for pure Python)
export GOOGLE_MAPS_API_KEY=...        # key with the Routes API enabled

# Pilot test case (calls Google once, then reuses the stored response)
opennav case run smyrna-to-atl --provider google --map out/route.html --geojson out/route.geojson
opennav case run smyrna-to-atl --provider google --refresh     # force a new API call
opennav case run smyrna-to-atl --format json

# Ad-hoc lookup with Google (developer tool: one billed API call, sends both addresses to Google)
opennav route "46 Rumson Ct, Smyrna, GA 30080" "6000 S Terminal Pkwy, Atlanta, GA 30337" --depart "wed 08:00" --provider google

# Open source backend (needs coordinates until a geocoder is plugged in)
opennav route "33.8790,-84.5000" "33.6407,-84.4277" --provider osrm --osrm-url http://localhost:5000
```

Departure accepts `now`, `wed 08:00`, `friday 5:30pm`, `9am`, or an ISO time
like `2026-11-18T08:00` (local to `--tz`, default `America/New_York`).
Google only models traffic for departures in the future.

### Departure sweep (local, modeled)

Compare when to leave using only OpenNav's own engine (no API calls):

```bash
opennav sweep "33.8976,-84.4945" "33.6392,-84.4430" --start "wed 07:00" --count 5 --interval-min 15 --tz America/New_York
```

`--start` is required (`now` is not accepted), `--interval-min` must be positive
and `--count` is 1-96. Endpoints are resolved and the engine loaded once; each
departure is then routed independently. Each row shows departure, arrival, ETA,
delay versus free flow and the preferred road, flags `EARLIEST ARRIVAL` and
`SHORTEST DRIVE` separately (waiting can shorten the drive yet arrive later;
ties are all flagged) and notes where the preferred road changes. Add
`--format json` for machine-readable output. These are **modeled predictions**
from OpenNav's time-of-day traffic model, not observed traffic.

### Batch routing (offline, streaming)

Route many coordinate pairs from a CSV, using only prebuilt regions (part of #52):

```bash
opennav batch trips.csv results.csv        # "-" means stdin / stdout
```

Input columns (exact names, any order, extra columns ignored):
`id,origin_lat,origin_lon,destination_lat,destination_lon,departure`.
`departure` is ISO 8601 **with a UTC offset** (`2026-11-18T08:00:00-05:00` or `...Z`); the
traffic model reads that offset's own wall clock. Output is `id,distance_m,duration_s,error`:
exactly one row per input row, in input order, `id` echoed verbatim (duplicates allowed).
Blank lines are not records.

- A row that cannot be routed (non-numeric, non-finite or out-of-range coordinate, missing or
  offset-less departure, wrong field count, point outside every region, snap or no-route failure)
  gets an empty distance/duration and a message in `error`. It is never counted as a route.
  Failed rows do not change the exit code; the run ends with a `rows / routed / failed` summary on stderr.
- A bad header, unreadable input or unusable path stops the run (exit 2) before any output is
  created. Invalid UTF-8 found later keeps the rows already written and stops there.
- Rows are read, routed and written one at a time (flushed per row), so memory does not grow with the file.
- Strictly offline: nothing is downloaded or built. A region without a current prebuilt graph
  (`opennav data build --region NAME`) turns its rows into `not prebuilt` errors.
- OUTPUT is created exclusively and never overwritten (an existing file, including INPUT, is refused).
- Routes use the single best path with no alternatives, through `route_summary` when available
  and otherwise `route_points`; results match the interactive router to 0.1 m / 0.1 s.

**Optional grouping (`--group-window N`, #59).** Off by default; the default stays row-at-a-time
streaming with a flush per row. With `--group-window 5000`, up to 5000 rows (at most 100000) are read
into a buffer; rows in it that share an origin, an engine and a departure *minute* (weekday and
clock minute in the row's own offset, which is all the traffic model reads) share one forward search
instead of one each, and the buffer is written, in input order, before the next is read. Memory is
bounded by N rows, not by the file, and output is flushed per buffer rather than per row.

- Output is byte-identical to the default mode. A shared result is used only when it is provably the
  one `route_summary` would give; otherwise that row is routed on its own, with the same result or error
  text. Declines: destination on an edge the origin also snaps to, destination edges or any
  node on the chosen path within 1e-6 s of a different route (a tie), snap failures, unreachable
  destinations, anything unexpected.
- It only helps when many rows share an origin *and* sit in the same buffer, e.g. a depot fanned out to
  customers; sort or group such input by origin first. Rows with unique origins gain nothing and cost
  a few buffered rows' worth of memory. It applies only to the built-in `route_summary` router.
- The closing summary adds how many rows came from shared searches.
- On the local Atlanta graph, 320 rows from 8 origins took 30 s grouped versus 127 s default
  (identical output); your speedup depends on how many rows share each origin.

## Notes and limits

- Google's Routes API gives traffic-aware time for the whole route but only
  free-flow time per step. Per-step times are estimated by spreading the
  traffic delay over the congested steps (`traffic.distribute_delay`).
- Google Maps' web UI groups steps into 3 or 4 high-level legs; the API returns
  the detailed turn list. The grouped legs from the reference screenshot are
  recorded in the case file for later comparison.
- OSRM has no live traffic and no geocoder; durations are free-flow.

## Tests

```bash
python -m pytest
```

Tests run offline against payloads in the real response shapes.
