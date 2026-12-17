# Tile package: build, read, verify, and what it does not do yet

Implements the first executable slice of #57 against the design in [national-tiles.md](national-tiles.md)
(#56). Code: `opennav/tiles/`. Tests: `tests/test_tiles.py`, `tests/test_tiles_cli.py`. The monolithic
engine (`opennav.engine`, `Engine`, `opennav serve/route/score`) is **unchanged** and is the oracle for
every parity test. Nothing here is national, fast, or memory-certified; see "Not done" below.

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
  the oracle's. An edge whose geometry crosses a cut is found because the snap uses each tile's geometry extent,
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

**Limits, stated plainly:** the tile router is car only. A routable hgv graph exists only monolithically
(`engine.union.build_union(...).view("hgv@1")`, or `build_graph(parquet, profile=HGV1)`); the tile package does not
yet store hgv arcs, bans or node context, so tile-level P7 waits for the streaming builder (work-plan step 3).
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
  with the original graph. The Atlanta benchmark does this automatically. Set `snap_order=True`
  to require the sidecar. Without it the router uses stable edge keys and flags ambiguous choices
  with `TileSnap.tie`. Use `snap_mode='radius'` for the previous all-edges-in-radius rule.
* Projection latitude is the manifest's `proj_lat0` = the build graph's median node latitude (the oracle's
  value); a national package needs a per-tile constant (design R5), not done.
* Columns are float64 / int32 (test-grade); no f32/f16 production quantisation, no compacted geometry.
* Tiles are read whole with `read_bytes`; no mmap, `pread` or `fadvise`.

## Not done (gaps against #56/#52, so nothing here may be read as a gate pass)

* **No overlay/shortcuts** (design 7.2-7.5) and no validity keys: the router is a plain heap Dijkstra in Python.
  It is a correctness reference, not a speed path. No 50 ms/trip claim, no 100,000-trip run.
* **No memory certification.** The cache bound is a byte count of this process's tile bytes and derived arrays, not
  a cgroup figure; the dev host is Windows. No `Ledger`/`CgroupMeter`; G6/G9 are unevaluated.
* One departure/time key per call; weights are recomputed per tile on first touch for each key.
* One core for the traffic model (design R4): fine for one metro, wrong nationally; the build is single-process and
  pure Python (about O(edges) Python loops), so it will not scale to a national build as is.
* No guidance sidecar (names, signs); no alternatives; no multi-hop restrictions (inherited).
* No `tiles diff`, no package signing, no concurrent-worker sharing (each process has its own cache).
* The builder materialises the whole `RoadGraph` and its `Router._build_turns` arcs in memory: only metro-size
  inputs are practical today.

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

`python -m pytest tests/test_tiles.py tests/test_tiles_cli.py` (~20 s). Two-tile fixture (cut at lon 0: crossing one-way
edge with a height rule, crossing primary, restricted gate, edge geometry bulging across the cut, car-denied
truck-allowed crossing, three turn bans: crossing as to-edge, crossing as from-edge, vehicle-conditioned) with
routes both ways, free flow and 08:00, vs the monolithic `Router`; a generated 63-node grid cut into 8 tiles with
random one-ways, gates and bans and 80 random pairs; cache-size/tile-order/query-order independence;
integrity failures; byte-identical rebuild; vehicle metadata.
