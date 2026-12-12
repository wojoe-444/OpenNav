# Travel-time and distance matrices (`Region.matrix`)

Many-to-many drive times and road distances from a loaded region, offline. Built on the same
summary routing as `opennav batch` (#55, #59, #66). Nothing here downloads data or calls a service.

```python
import opennav as nav

atl = nav.open("atlanta")                       # prebuilt local data only
stores = [(33.7490, -84.3880), (33.7756, -84.3963), (33.8463, -84.3621)]
homes  = [(33.6407, -84.4277), "33.9526,-84.5499", (33.7490, -84.3880)]

m = atl.matrix(stores, homes, depart="wed 08:00")
m.shape                 # (3, 3): row i = stores[i], column j = homes[j]
m.duration_s[0, 1]      # seconds; m.minutes is the same array / 60
m.distance_m[0, 1]      # meters;  m.km and m.miles are derived
m.status[0, 1]          # "ok", "unreachable", "no_road" or "error"
m[0, 1]                 # MatrixCell(origin_index=0, destination_index=1, status=..., ...)
m.errors                # {(i, j): message} for every cell that is not "ok"
m.counts()              # {"ok": 9, "unreachable": 0, "no_road": 0, "error": 0}
m.to_records()          # list of dicts; failed cells have None for distance and duration

atl.matrix(stores)      # destinations=None: the square stores x stores matrix
```

## What each cell means

By default, cell `(i, j)` is exactly what
`Region.route(origins[i], destinations[j], depart, alternatives=False)` reports for its route:
`result.best.distance_m` and `result.best.duration_s`. It uses the same snapping, traffic model,
turn costs and partially driven first and last edges. The tests check this cell by cell to a relative
error of 1e-12, including with traffic off (`nav.open(..., traffic=False)`).

With alternatives on (the default for `Region.route`), the provider re-sorts its candidates by
reported ETA. The recommended route can then be one of its alternates that is slightly faster by that
measure than the search optimum. The matrix cell is still one of that trip's `options`, and never faster
than its recommended route.

Set `alternatives=True` on `matrix` or `iter_matrix` to match the recommended
route from a default `Region.route` call. This slower mode searches alternatives
for each distinct pair within a chunk and returns the winning distance and ETA.

## Inputs, order and departure

* Origins and destinations accept anything `Region.route` does: `LatLon`, `(lat, lon)`,
  `"lat,lon"`, `{"lat", "lon"}` or a local address. Every input is resolved and validated
  before any routing. A bad one raises `ValueError` naming it (`destinations[3]: ...`).
* Rows follow `origins` and columns follow `destinations` exactly as given. Duplicates keep their
  own rows and columns, with identical values.
* One departure applies to the whole matrix. It is resolved once, so `None` or `"now"` cannot change
  partway through. It is converted to the region's timezone (a naive datetime is region-local), as in
  `Region.route`. `m.departure` is the timezone-aware departure that was modeled.

## Unroutable cells

A failed cell is never a number. Its distance and duration are `NaN`, its `status` says why, and
`m.errors[(i, j)]` holds the message `Region.route` would raise:

| status | meaning |
| --- | --- |
| `unreachable` | both ends are on roads, but no legal drive connects them (one-way streets, islands) |
| `no_road` | the origin or destination has no drivable road nearby |
| `error` | anything else; the message names it. One failed cell never stops the matrix |

For pandas, Polars or GeoPandas tables (row IDs, streaming frames, GeoDataFrame inputs in any CRS) see
[dataframes.md](dataframes.md).

## Streaming large matrices

`Region.matrix` holds the whole result in memory and refuses more than
`opennav.matrix.MAX_MATRIX_CELLS` (4,000,000) cells. For anything larger, or to write results as you go,
stream chunks of whole origin rows:

```python
for chunk in atl.iter_matrix(origins, destinations, depart="wed 08:00", chunk_rows=32):
    for cell in chunk.cells():                 # row-major, global indices
        write(cell.origin_index, cell.destination_index, cell.duration_s, cell.status)
    # or use chunk.duration_s / chunk.distance_m / chunk.status (rows chunk.origin_indices)
```

Chunks arrive in origin order and are computed lazily: only the chunk being consumed is routed.
A chunk holds at most `chunk_rows` rows, and at most `MAX_CHUNK_CELLS` (1,000,000) cells unless a
single row is wider. Memory therefore depends on the chunk and the number of destinations, not on the
number of origins.

## How it is fast, and stays exact

For each distinct origin, the matrix runs one shared forward search over all destinations
(`engine.batch_search.shared_origin_summaries`). A cell takes the shared answer only when that search
proves it equals the single-route answer: no near-ties, and the destination is not on the origin's own
edge. Every other cell falls back to `route_summary` on its own. A repeated origin within a chunk reuses
its row. A repeated destination is searched once per row.

Synthetic benchmark (`python benchmarks/matrix_synthetic.py`, grid of two-way streets; not real road
data). It compares one `route_summary` per cell with `Region.matrix`, with exact parity on every cell
in every run:

| graph | matrix | per-cell | `Region.matrix` | shared cells | streamed peak heap |
| --- | --- | --- | --- | --- | --- |
| 900 nodes / 3,480 edges | 40 x 40 | 2.46 s | 1.84 s (x1.3) | 1598 / 1600 | 0.53 MB |
| 1,600 nodes / 6,240 edges | 10 x 40 | | 0.38 s (x2.4) | | 0.88 MB |
| 1,600 nodes / 6,240 edges | 80 x 40 | | 2.39 s (x2.5) | | 0.90 MB |
| 6,400 nodes / 25,280 edges | 20 x 60 | 6.04 s | 1.10 s (x5.5) | 1200 / 1200 | 3.49 MB |

The speedup grows with graph size, because the shared search saves whole-graph Dijkstra runs. On
small graphs, per-destination snapping and tie checks dominate. Streamed peak heap stays flat when
origins grow 8x. These are single-machine synthetic timings (Windows, Python 3.12). They are not
Atlanta, national or #52 evidence.

## Limitations

* Distance and ETA only: no geometry, steps or alternatives per cell. Use `Region.route` for those.
* One departure per matrix. For several departure times, run one matrix per time.
* Every cell is still at least a snap plus a search. There is no many-to-many contraction or
  bucket algorithm, so cost grows as origins x (search + destinations).
* A traffic-off region (`traffic=False`) routes every cell through the full provider without a
  shared search. That path is exact but slower.
* A single origin row is the smallest unit of work and memory. An extremely wide row (millions of
  destinations) is held whole.
* Single process. It does not use the native kernel (#64) or parallel workers.
