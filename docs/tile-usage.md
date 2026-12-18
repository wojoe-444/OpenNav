# Tile package: build, read, verify, and what it does not do yet

Implements the first executable slice of #57 against the design in [national-tiles.md](national-tiles.md)
(#56). Code: `opennav/tiles/`. Tests: `tests/test_tiles.py`, `tests/test_tiles_cli.py`. The monolithic
engine (`opennav.engine`, `Engine`, `opennav serve/route/score`) is **unchanged** and is the oracle for
every parity test. Nothing here is national, fast, or memory-certified; see "Not done" below. The package can be
built in bounded memory by the streaming builder (below). A 25 M-edge multi-state package has been built and measured
(work-plan step 8): see [multistate-results.md](multistate-results.md).

## Use

```python
from opennav.tiles import build_tiles_from_parquet, TileStore, TileRouter, check_build_parity, parity_ok

build_tiles_from_parquet("segments.parquet", "pkg/", tile_target_edges=15000)  # offline, local file
store = TileStore("pkg/", verify="full")             # manifest hash chain + every tile's SHA-256
router = TileRouter(store, cache_bytes=150_000_000)  # per-process bounded LRU
r = router.route((33.75, -84.39), (33.80, -84.30), departure)   # departure: tz-aware datetime, or None + traffic=False
r.distance_m, r.duration_s, r.cost, [hex(e.key) for e in r.edges], r.tiles_touched
```

`build_tiles(graph, out_dir, ...)` cuts an already-built `RoadGraph` (no vehicle metadata then).
`python -m opennav.tiles build SEGMENTS.parquet OUT [--tile-edges N]` and `python -m opennav.tiles verify PKG`
do the same from a shell. `check_build_parity(store, graph)` compares a package with the graph it was
cut from, by key (edges, nodes, every arc incl. cross-tile ones, ghosts, node context, geometry); all-zero
differences and `parity_ok(...)` are the pass condition.

Routing semantics are those of `Router.search` + `route_summary` (line-graph Dijkstra, turn costs, restricted-entry
penalty as routing-only cost, start-copy states, fractional first/last edge, real seconds from
`routing=False` turn costs). Costs are not stored: they are recomputed per tile with the oracle's own
`CostModel` code, so `Params` (turn delays, time factors, calibration output) can change without a rebuild.
Exception: `urban_radius_m` and `urban_gamma` are baked into the stored traffic column; the loader refuses
other values (`TileMismatchError`).

## Streaming builder (bounded memory, all cores)

`build_tiles_from_parquet` above holds the whole `RoadGraph`, its turn arcs and Python loops over every edge;
it cannot build more than a metro. `opennav/tiles/stream.py` writes **the same package** from the same Overture
segments parquet without ever holding the graph (design work-plan step 3):

```python
from opennav.tiles.stream import build_tiles_streaming
build_tiles_streaming("segments.parquet", "pkg/", tile_target_edges=15000, workers=16, memory_mb=16000)
```
```
python -m opennav.tiles build-streaming SEGMENTS.parquet|DIR OUT [--tile-edges N] [--workers N] [--memory-mb MB]
                                        [--work-dir DIR] [--order canonical|file] [--traffic global|anchored]
                                        [--anchor NAME=W,S,E,N ...] [--anchors-file PATH] [--national]
                                        [--data-version V] [--keep-work]
                                        [--profile car@1|hgv@1] [--snap-order]
```

`--snap-order` (`snap_order=True`) also writes the snap-order sidecar (`snap-order/`, `snap-order.json`, 4 bytes
per edge; see "Deviations" below) **without the monolithic graph**: stage 1 appends each batch's edges in
`build_graph`'s edge order, so an edge's monolithic index is the number of edges in earlier batches plus its rank
in its batch. Stage 3 carries that index (4 bytes per owned edge in the edge spills) and stage 5 writes each
tile's file next to its `.otile`; the index is written after the manifest, whose hash it carries. The files are
byte-identical to `write_snap_order(build_graph(SEGMENTS), OUT)`: tested on random corpora split over many
batches, two input files and two workers (`tests/test_stream_build.py`), and measured on Atlanta (64 tiles,
1,010,903 edges: all 64 rank files and the index identical, 4,043,612 bytes; the tiles and manifest unchanged).
The tiles keep G2 (row-shuffle byte identity); the ranks themselves follow row order, as the oracle's edge index
does. A rebuild removes any snap-order sidecar already in `OUT` (it belonged to the old manifest). Off by default:
with the sidecar the router resolves snap ties by the oracle's order instead of flagging them (`TileSnap.tie`),
which can change the snapped edge of a tied point, so existing measured outputs would move.

The input is one parquet file or a directory of `*.parquet` read in name order (row ordinals continue across files).
Stages, each parallel over independent slices that spill to `--work-dir` (default `OUT.work` beside `OUT`,
removed at the end):

| Stage | Unit of work | What it does |
|---|---|---|
| map | row batch | the per-row loop of `build_graph` and `scan_vehicle_rules` (same helper functions, same arithmetic), writing edge, piece-end and ban records; connectors become 128-bit hashes |
| nodes | connector bucket | node coordinates (those of the smallest `(segment id, piece, end)` piece end, graph build 2), node key (smallest piece end of the profile, as `_stable_node_keys`), out-degree |
| plan | main, chunked | exact global median latitude (bisection over sorted spills), Morton boundaries with `plan_boundaries`' greedy rule over a chunked merge, tiles grouped to fit the budget |
| route | connector bucket / row batch | node -> tile; each edge to its owner tile's group, with a light copy for the head's tile; urban density contributions |
| urban | cell bucket | major-road length per cell, summed in `edge_key` order (the oracle's order since graph build 2); then 3x3 smoothing, normaliser and core |
| index, tiles | tile group | arcs (`_build_turns` rules incl. u-turns and bans), ghosts, node context, traffic columns, vehicle data, `.otile` |

The only cross-tile information a tile needs (the slot of its edges in the head tile, the local index of the reverse
edge) comes from a small per-tile key index written first. Hot loops are numpy; the per-row parse stays Python on
purpose: it calls the oracle's own numpy code so lengths and bearings are bit-identical (a Rust port would not be,
since `sin`/`cos`/`arcsin` may round differently). `_split_line` is reimplemented with Python floats and `bisect`
(only `+ - * /`, so it is exact; tested on random lines and on all 357,000 Atlanta rows).

**Memory.** `memory_mb` covers all processes. Per-worker share = `memory_mb / (workers + 1)`, and from it the
batch rows, the number of connector and cell buckets, the plan/key-check chunk and the edges per tile group are
derived (`_sizes`); none depends on the input size except the *number* of batches, buckets and groups. What does
grow with the input: the urban cell table (16 B per 1.5 km cell holding a major road; every tile worker maps it;
Atlanta 1,382 cells, a national build is estimated at <= 4 M cells = 64 MB), the tile list in the manifest, and
the parquet reader, which holds about one row group (`opennav.data.overture.fetch` now writes 131,072-row groups).

**Modes.** One option changes what is built, and each is recorded in the manifest's `builder` entry when it
is not the default:

* `--order canonical` (default) makes the two choices that could depend on the parquet's row order by content:
  a connector's coordinates are those of its smallest `(segment id, piece, end)` piece end, and urban density is
  summed in `edge_key` order. Any row order gives byte-identical tiles, and **the package is byte-identical to
  `build_tiles_from_parquet` (manifest and every tile)**, because the oracle makes the same two choices since
  graph build 2 (`engine.graph.GRAPH_BUILD`, gate G2; measured on Atlanta in [tile-gates.md](tile-gates.md)).
* `--order file` (legacy) reproduces graph build 1, the oracle before G2: the first piece end in file order and
  sums in edge order. Only for reproducing packages built before graph build 2; recorded in the manifest.
* `--profile hgv@1` (also `python -m opennav.tiles build --profile hgv@1`) writes an **hgv@1 package**: the
  edges, turn arcs, bans (vehicle conditions evaluated for its 4.0 m / 20 t truck), node context and traffic
  columns of `build_graph(profile=HGV1)`, with car speeds and the car cost model as its oracle has. Its
  x-edges are the pieces hgv@1 denies and car@1 allows. The manifest records `profile` and
  `profile_content_hash`; route it with `TileRouter(store, profile="hgv@1")` (or `NativeTileRouter`), which
  refuses any other profile or definition. One package per profile: no union tile package.
* `--traffic anchored` with `--anchor NAME=W,S,E,N` (repeatable; `--anchors-file PATH` adds one per line, `#`
  comments allowed, after any `--anchor`; at most 62 anchors in all) replays the oracle's `urban()`/`core` per anchor
  metro (design R4/P8). An anchor's input is the rows whose `bbox` meets the anchor box (computed from the geometry
  when the parquet has no `bbox` column), i.e. the rows `opennav data fetch` keeps for that region. Its median
  latitude, grid, density sums, normaliser and core are computed on those rows only. An edge takes the columns
  of the first anchor that contains its row; edges outside every anchor get `urban = inbound = dist_core_km = 0`,
  so their traffic factor is exactly 1.0 (free flow): **no traffic model outside calibrated metros**, by design,
  not by accident.
* `--national` is the versioned preset **national@1** = `--order canonical --traffic anchored` (anchors default to
  `opennav.data.regions.REGIONS`, today Atlanta). It also records each tile's median node latitude as
  `tiles[i].proj_lat0`. The top-level `proj_lat0` stays the global median. The router snaps per area (design R5,
  see "Snapping" below): with the anchor's `lat0` inside an anchor, else with the home tile's `proj_lat0`.

P8, tested on synthetic data: metro A's stored traffic columns are bit-identical whether A is built alone or
inside a shuffled package with a denser metro B, in anchored mode. The global mode does change them. Exactness
of an anchor's replay on real data needs the same rows as the region's own parquet (same release). In
`--order canonical` the row order does not matter. In `--order file` the rows must keep their relative order.

The Atlanta measurements below predate graph build 2: there, "the oracle" and the default mode meant graph build 1
(now `--order file`), and `--order canonical` is today's default and today's oracle.

### Measured on Atlanta (Windows laptop, 8 cores, 3 other agents running, single runs, not a gate)

Input: the local `segments.parquet` (357,000 rows, 57 MB; 1,010,903 edges, 435,503 nodes), `--tile-edges 16000`
(64 tiles). Peak memory is the sum of resident set sizes over the process tree, sampled every 0.2 s (Windows
working sets, which count shared DLL pages once per process, so the sum overstates real use).

| Builder | Wall | Peak memory | Output |
|---|---|---|---|
| `build` (in memory, 1 process) | 327.8 s | 2,412 MB | reference |
| `build-streaming --workers 6 --memory-mb 2048` | 68.0 s | 1,439 MB (main 311, each worker ~211) | byte-identical: manifest and 64/64 tiles |
| `build-streaming --workers 2 --memory-mb 600` | 117.2 s | 610 MB (main 257, workers 217) | byte-identical |
| `build-streaming --workers 1 --memory-mb 600` | 203.3 s | 392 MB (one process) | byte-identical |
| after #108 (`engine.access`, x-edges by `hgv@1`): `build` | 509.8 s | 2,292 MB | reference (2,556 x-edges) |
| after #108: `build-streaming --workers 6 --memory-mb 2048` | 82.4 s | 1,417 MB | byte-identical: manifest and 64/64 tiles |

G2/P1 on the streaming package: `check_build_parity` against a fresh `build_graph` of the same parquet passes
(`parity_ok` true). Edges are 1,010,903/1,010,903, nodes 435,503/435,503 and arcs 1,838,541/1,838,541 (27,973
cross-tile). Missing, extra, duplicate and unresolved counts are all 0, and every field difference is 0. The check
took 297.9 s with a 2,357 MB peak; that is the check, not the build. It ran before #108, which left the car graph
unchanged; the post-#108 package is byte-identical to the in-memory builder's.

The 6-worker build measured 68.0 s, 67.3 s and 103.6 s in three runs (the host was saturated by other agents;
the last run also sampled disk). Disk: spills plus package peaked at 476.5 MB (sampled every 0.6 s; the package
is 229.7 MB). Single-process stage times: map 131.0 s, nodes and plan 13.8, route 2.0, edges and urban 16.2,
index 6.1, tiles 15.3 (185.8 s). The per-row parse is 70 % of the CPU time.

**Spills, open files and map speed (review WP4.1, measured on Atlanta).** The main process holds at most one
spill open at a time, whatever the number of row batches (the duplicate-key check, median and plan read column
ranges file by file); before, the duplicate-key check opened every batch spill at once, which fails under
Linux's default `ulimit -n` of 1024 once a build has ~500 batches (the Lower 48 has thousands; reproduced on CI
by `test_many_batches_build_under_a_low_descriptor_limit`). Edge spills are partitioned by tile group
(`edges/pNNN/`) and each partition is deleted as soon as its last group's tiles are written; the map and route
spills are deleted after stage 3. The map stage computes haversine once per batch instead of once per line, and
converts only the non-null rows of nested columns to Python objects: same arithmetic, so every tile is
byte-identical. Same host, back to back, `--workers 2 --memory-mb 800`, before (`c92a0f2`) -> after:

| Mode | Wall | CPU (process tree) | Map stage | Peak disk (spills + package) | Manifest |
|---|---|---|---|---|---|
| default (canonical) | 209.5 -> 126.0 s | 171.8 -> 103.0 s | 154.8 -> 81.8 s | 480.6 -> 305.3 MB | `118e9086...`, identical |
| `--order file` | 183.2 -> 107.2 s | 163.1 -> 102.6 s | 131.6 -> 68.9 s | 480.6 -> 333.2 MB | `a5cd14e6...`, identical |
| `--national` | 179.2 -> 110.8 s | 179.2 -> 106.7 s | 134.2 -> 69.2 s | 480.6 -> 307.6 MB | `509218d2...`, identical |

The process-tree RSS peak did not change beyond run-to-run noise (574-707 MB before, 674-727 MB after); on
Atlanta it is set by the map workers, not by the main process.

Row order, measured by building Atlanta from the same rows shuffled (seed 7):

* `--order file`, which is also the old builder: **0 of 64 tiles identical**. 86,585 node coordinates move, by
  up to 2.2e-5 deg (~2 m), because Overture gives a connector slightly different coordinates in different
  segments. That moves Morton cuts. `urban` changes on 816,245 edges by <= 1.2e-15 relative (summation order).
  Edges, arcs, bans, geometry, lengths, bearings and node context are equal by key. So G2's "shuffled parquet
  -> byte-identical tiles" does **not** hold for the oracle on real data. The fixture test passes only because
  its connectors coincide exactly.
* `--order canonical`: **64 of 64 tiles byte-identical** under the shuffle. Against the oracle (unshuffled),
  every edge key, all 1,838,541 arcs, geometry, lengths, flags, speeds, bearings, `inbound`, `dist_core_km`,
  vehicle refs and node context are equal by key. 86,519 node coordinates differ (<= 3.0e-5 deg). As a result,
  168 node keys differ (nodes without a car edge hash their coordinates) and so do the Morton cuts. `urban`
  differs on 795,495 edges by <= 1.0e-15 relative.
* `--national` on Atlanta, with the default `atlanta` anchor, which every row meets: 64 of 64 tiles are
  byte-identical to `--order canonical`. The anchor replay equals the global model when the input is the
  region.

### National estimate (an extrapolation, not a measurement)

Method: the single-process stage times above are CPU time per Atlanta edge. Every stage is linear in edges: it
does a fixed amount of work per record, and sorts within buckets and groups of fixed size. That time is scaled
to 10^8 directed edges (x 98.9) and divided over cores at an assumed parallel efficiency of 0.6-0.9. Not
measured: anything above 1.01 M edges, Linux, and the 16-core host. Treat these as planning figures, not
results.

| Quantity | Atlanta (measured) | 10^8 edges (estimate) |
|---|---|---|
| CPU time, one process | 185.8 s | ~18,400 s (~5.1 CPU-hours on this laptop's cores) |
| Wall time, 16 workers | - | ~20-35 min (estimate made before the map speed-up above) |
| Tiles at `--tile-edges 15000` | 64 at 16,000 | ~6,700 |
| Package | 229.7 MB (227 B/edge) | ~23 GB |
| Peak disk (spills + package) | 476.5 MB | ~47 GB; reserve 60 GB |
| Peak memory | sum of RSS <= budget in all runs above | set by `--memory-mb`; 16 workers at 16,000 MB derive ~31,000-row batches, ~90 connector buckets and ~376,000-edge tile groups (est. 0.4-0.9 GB per process) |
| Input parquet | 57 MB for 357,000 rows | ~5-6 GB for ~35 M rows (2.83 edges per row) |

A multi-state package of ~15 M edges scales the same way: ~3.4 GB package, ~7 GB peak disk, a few minutes on
16 cores (estimate). **Measured since then** ([multistate-results.md](multistate-results.md)): 24,998,416 edges in
1,605 s with 4 workers on this laptop, a 6.19 GB package (247 B/edge) and 12.7 GB peak disk.

## Package layout

```
pkg/manifest.json          written last; includes manifest_hash (SHA-256 of the rest) and per-tile sha256/bytes
pkg/tiles/NNNNN.otile      magic + JSON header + 64-byte-aligned little-endian numpy columns (no pickle)
```

* **Partition**: Morton (Z-order, 32 bits/axis, 64-bit code) ranges of node coordinates, cut between distinct
  codes only, ~`tile_target_edges` owned edges each, or explicit `boundaries=[codes]`. A node belongs to one
  tile. Boundary `2**63` is exactly the line lon = 0 (used by the two-tile fixture).
* **Ownership**: node -> its tile; directed edge -> tile of its tail; turn arc -> tile of the node it happens at.
  An arc whose incoming edge lives elsewhere stores a **ghost** (class, flags, length, end bearing: exactly what
  turn costing reads). Each ban is applied by exactly one tile, so none is lost or doubled at a cut.
  Node context (`node_roads`, `node_arterials`) and the traffic columns are computed on the whole graph at
  build time, so a boundary node is identical on both sides.
* **Keys** (`edge_key`, `piece_key`, node keys): 64-bit blake2b of content, independent of parquet row order.
  Tiles are laid out by key, so a rebuild from shuffled rows is byte-identical (tested).
* **Snapping**: tiles are visited nearest-extent first, each loaded transiently; exact distance/fraction arithmetic is
  the oracle's. The projection latitude is chosen per query (design R5, `TileStore.proj_lat0_at`): inside a
  national@1 anchor box, that anchor's `lat0` (its rows' median node latitude, which is exactly the latitude of
  a monolithic graph of that region); elsewhere the home tile's `proj_lat0` when the package records one; otherwise
  the manifest's `proj_lat0` (every package that is not national@1, so a metro package snaps as its oracle does). An edge whose geometry crosses a cut is found because the snap uses each tile's geometry extent,
  not its node ownership. Nothing within `r_max_m` (default 2 km) -> `SnapError` (an exclusion, never a route).
* **Cache**: `TileCache` is an LRU bounded by bytes (file bytes + derived weight arrays). Tiles in use are pinned;
  if one pinned tile exceeds the cap the cache counts an `over_budget` event instead of failing. A query
  needs only the tile of the node it is expanding, so `cache_bytes=0` still routes (and gives identical
  results: tested bitwise). Stats: hits, misses, evictions, bytes_read, peak_bytes, over_budget.
  `max_states` caps one query's touched states (`SearchLimitError`).

## Integrity

Fails closed with `TileIntegrityError`: missing or edited manifest (hash chain), unsupported schema, tile file
missing/extra/wrong size (at open), SHA-256 mismatch (at open with `verify="full"`, and at every tile read
by default), tile header whose `data_version`/`tile_id` disagree with the manifest (a tile from another
package, even when the manifest has been re-chained to match the swapped file). Tested one by one.
This detects corruption and accidental mixing; the hash chain is not a signature (anyone who can rewrite the
whole directory can rewrite the manifest).

**Runtime allowed-edge check** (design 7.5, G4; `opennav.tiles.allowed.PathGuard`). Before a tile router
returns a route, it counts it and, depending on the mode, checks it against the *package* (never the sidecar that
produced it). Each edge must be a stored routable edge of its tile with the stored key, not an x-edge, and each
consecutive pair must be a stored turn arc. A violation raises `PathViolationError` (a `TileIntegrityError`),
so the route is never returned, and it is counted. Modes: `TileRouter(..., path_check=...)`, or the
environment variable `OPENNAV_PATH_CHECK`:

* `sample:N` (default `sample:1000`): one route in N, uniformly (routes N, 2N, ...; before WP1 the first route
  was always checked too, which made short benchmark runs pay a long-trip check per worker);
* `all`: every route (the test suite and gate runs use this);
* `off`: counting only.

A check reads each tile on the route once per visit (one pass in route order), through its own 16 MB cache, reported on the ledger line
`path_check`. Counters are in `router.path_guard.stats()` (`routes`, `checked`, `violations`, `seconds` spent checking).

## Vehicle restrictions: what is preserved

Access semantics live in `opennav/engine/access.py` (see [access-profiles.md](access-profiles.md)). The oracle's
`build_graph` evaluates profile `car@1`, drops car-denied edges and ignores `when.vehicle` rules. When built **from
the parquet** (`build_tiles_from_parquet`), the tiles additionally keep, with the same piece enumeration:

* per car edge, the applicable rules carrying a `when.vehicle` predicate (height/width/length/weight/axle_count),
  in stored order, with value/unit kept raw and `value_si` where the unit is understood (now including `st`,
  the US short ton) (`TileStore.load(t).vehicle_rules_of(local)`);
* "x-edges": directed pieces `car@1` denies but `hgv@1` allows (hgv/truck modes, vehicle predicates evaluated
  for a 4.0 m / 20 t truck), as **non-routable** records with endpoints, length, class and rules
  (`tile.x_edges()`); manifest totals count them;
* a count of turn bans with `when.vehicle`.

**Limits, stated plainly:** a car package routes car@1 only; an hgv@1 package (`--profile hgv@1`, see "Modes")
routes hgv@1 only, with its own arcs, bans and node context (P7 on tiles in [tile-gates.md](tile-gates.md)).
x-edges carry no geometry or node keys, only endpoints; per-ban vehicle conditions are not stored in tiles (the
oracle's ban set has no provenance), only counted, and `car@1` still applies vehicle-conditioned bans to cars as the
oracle does (tested, documented, not endorsed); `build_tiles(graph)` without the parquet preserves nothing of this
(manifest says `vehicle_metadata: absent-or-none-found`).

## Deviations from the design (deliberate)

* Morton codes are 64-bit (32 bits/axis), not 32-bit total: the 16-bit/axis grid is ~600 m and cannot express
  the fixture's cut.
* Keys hash `(segment id, piece ordinal, direction)`, not connector ids: `RoadGraph` does not keep them.
* Default snapping considers owners of the 64 nearest densified vertices, subject to `r_max_m`.
  Exact ties at the 64th vertex can differ from the monolithic KD-tree. To reproduce the monolith's
  0.05 m tie preference, call `opennav.tiles.snap.write_snap_order(graph, root)` after each build
  with the original graph, or build with `build-streaming --snap-order` (same files, no graph). The Atlanta
  benchmark does this automatically. Set `snap_order=True`
  to require the sidecar. Without it the router uses stable edge keys and flags ambiguous choices
  with `TileSnap.tie`. Use `snap_mode='radius'` for the previous all-edges-in-radius rule.
* Projection latitude: per area (R5, "Snapping" above). Outside every anchor a national@1 package projects at the
  home tile's median latitude, so such snaps depend on the tiling and match no monolithic oracle exactly.
* Columns are float64 / int32 (test-grade); no f32/f16 production quantisation, no compacted geometry.
* Tiles are read whole with `read_bytes`; no mmap, `pread` or `fadvise`.

## Not done (gaps against #56/#52, so nothing here may be read as a gate pass)

* `TileRouter` itself is a plain heap Dijkstra in Python: a correctness reference, not a speed path. The shortcut
  path is the prepared sidecar of `NativeTileRouter` ([native/tiles.md](../native/tiles.md)), which carries a full
  validity key (profile, tile hashes, cost model, time key, params) and fails closed on any mismatch; parity tests
  and gates are in [tile-gates.md](tile-gates.md). No 50 ms/trip claim, no 100,000-trip run.
* **No memory certification.** The cache bound is a byte count of this process's tile bytes and derived arrays, not
  a cgroup figure. `Ledger`, `CgroupMeter` and `opennav tiles measure` now exist; see [measurement.md](measurement.md)
  for measured G0/G6 numbers. G6 as written is not met yet: the uncapped `memory.peak` is 416 MB on Linux, because
  page cache is not bounded. G9 is unevaluated.
* One departure/time key per call; weights are recomputed per tile on first touch for each key.
* Traffic model (design R4): the default is the oracle's single normaliser and core over the whole input. That is
  right for one metro and wrong nationally. `--national` replays it per anchor metro and stores no traffic
  elsewhere (see "Streaming builder"). Clusters beyond the configured anchors (for example CBSA polygons) are not
  done, so traffic outside anchors is free flow.
  P8 on Atlanta (national@1 with a second synthetic metro) is measured in [tile-gates.md](tile-gates.md): the
  stored columns and, since the per-area projection latitude (R5), independently snapped ETAs are unchanged.
* No guidance sidecar (names, signs); no alternatives; no multi-hop restrictions (inherited).
* No `tiles diff`, no package signing, no concurrent-worker sharing (each process has its own cache).
* `build_tiles_from_parquet` and `build_tiles(graph)` still materialise the whole graph; use `build-streaming` for
  anything larger than a metro. The multi-state run (work-plan step 8) is in
  [multistate-results.md](multistate-results.md). The national run (step 9) is not done, so the national figures
  above are estimates.
* The streaming builder keeps the oracle's semantics, including its quirks: `vehicle`-conditioned bans
  apply to cars, `during` and multi-hop bans are dropped, and u-turns use the profile's out-degree. It calls
  `engine.access` (the package's profile for edges and bans, the other profile for x-edges), exactly as
  `build_graph` and `scan_vehicle_rules` do. hgv@1 is a separate package per profile, not a union tile package:
  the geometry is stored twice.

## Measured on local Atlanta data (one run, Windows dev host, not a gate)

Cut the existing local `graph.pkl` (1,010,903 edges, 435,503 nodes; no download) into 64 tiles (target 16,000 edges;
229.6 MB, largest tile 3.9 MB; 27,973 of 1,838,541 arcs cross a cut; 4,209 bans): build 33 s, full verify 1.2 s,
`check_build_parity` over every edge, node, arc, ghost, node-context and geometry: **0 differences**. 40 random
origin/destination pairs within ~6 km of each other, alternating free flow and 08:00 traffic, vs the monolithic
`Router` (cache cap 24 tiles = 94 MB): 37 compared (3 skipped as snap ties, 0 snap differences), **0 path
differences, worst relative error of cost/distance/ETA 0.0**, 35 of the 37 routes crossed a cut (up to 41 tiles in
one route). **Efficiency finding:** the cache stayed within ~4 % of its cap (peak 98.2 MB) but the heap search
interleaves tiles, so with a working set larger than the cap it thrashed: 40,947 loads, 148 GB read, ~19 s per
pair on average. Correctness does not depend on this; the performance gate (G7a/G8) is open and needs the design's
overlay or at least a tile-ordered search. Script and log lived in the session scratchpad, not in the repo.

## Tests (all offline)

`python -m pytest tests/test_tiles.py tests/test_tiles_cli.py tests/test_stream_build.py` (~1-2 min).
`tests/test_stream_build.py` checks that the streaming package is byte-identical to the in-memory builder: on the
fixture (3 tilings), on the bans grid, and on three random corpora. The corpora have multi-connector and loop
segments, connectors with differing coordinates, links, parking, vehicle rules, heavy-only pieces, and bans with
heading, final heading, `during` and vehicle conditions. They are built at default sizes and with tiny
batches, buckets, chunks and groups, with 1 and 2 workers, from one file and from a split directory, and they
pass `check_build_parity`. The file also covers: canonical order byte-identical under shuffles, file order
equal to the oracle on shuffled input, anchored P8, and the CLI. Two-tile fixture (cut at lon 0: crossing one-way
edge with a height rule, crossing primary, restricted gate, edge geometry bulging across the cut, car-denied
truck-allowed crossing, three turn bans: crossing as to-edge, crossing as from-edge, vehicle-conditioned) with
routes both ways, free flow and 08:00, vs the monolithic `Router`; a generated 63-node grid cut into 8 tiles with
random one-ways, gates and bans and 80 random pairs; cache-size/tile-order/query-order independence;
integrity failures; byte-identical rebuild; vehicle metadata.
