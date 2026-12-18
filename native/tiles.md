# Opt-in disk-backed tile sweeps (#57/#58)

`NativeTileRouter` consumes a normal [tile package](../docs/tile-usage.md), not the
monolithic graph. No extra preprocessing or format changes are required. For repeated
queries, optionally prepare a checked sidecar with the same profile and package.
Build and test from the repo root (PowerShell, separate target to avoid replacing a loaded DLL):

```powershell
$env:PATH = "$HOME\.cargo\bin;$env:PATH"
cargo build --offline --release --lib --manifest-path native/Cargo.toml --target-dir native/target/tile-sweep
$env:OPENNAV_TILE_LIBRARY = 'native/target/tile-sweep/release/opennav_shortcuts.dll'
python -m pytest -q tests/test_native_tiles.py
```

On other platforms point `OPENNAV_TILE_LIBRARY` at the corresponding `.so` or `.dylib`.
Alternatively pass `library=` to the constructor. The default is the ordinary native release
library, which must include the `opennav_tiles_*_v1` exports. There is no automatic fallback.

```python
from datetime import datetime
from opennav.tiles import TileStore
from opennav.tiles.native import NativeTileRouter

router = NativeTileRouter(TileStore('pkg'), cache_bytes=32_000_000)
source = router.snap(33.75, -84.39)
target = router.snap(33.80, -84.30)
route = router.search(source, target, datetime.fromisoformat('2026-11-18T08:15:00-05:00'))
print(source.tie, target.tie, route.distance_m, route.duration_s, route.cost)
print(router.cache.stats, router.last_sweeps, router.last_expansions)
```

## Search and memory

Without the sidecar Python handles SHA checks, decoding, snapping and the existing `LoadedTile.derive`
cost model. Rust owns the directed search and requests one turn-owner page per sweep.
Each page has CSR offsets, outgoing local edges, clamped turn-plus-edge weights and
successor tile/slot pairs. No foreign pointer survives a sweep. Each source direction
has a separate start copy; a target behind it on the same edge requires re-entry.
Target offsets and the minimum arc cost follow the monolithic router. Path unpacking
groups by turn owner (including foreign incoming ghost slots) and sums in path order,
using fractional edge times and `routing=False` turns for ETA.

The cheapest queued arrival selects a tile. The local heap drains in cost order, even
if a cheaper arrival is pending elsewhere. Strict improvements always enqueue again,
including previously expanded states. Every label represents a legal walk, and every
improvement propagates unless its prefix is already no cheaper than the best complete
route. Positive weights, including the final offset arc, make that pruning safe. Only
an empty frontier or a global minimum at least the best complete cost ends the search.
This is not a heuristic corridor or a shortcut approximation.

* The raw `TileCache` receives the smaller of 1/4 of the budget and three times the largest
  file. The rest is a query-local LRU of copied turn pages; no file-backed NumPy view
  pins raw bytes there. Pages cannot leak weights between departures. Zero cache works.
  `cache.stats` counts raw tile requests/reads across snapping, search and unpacking.
  `page_misses` counts weighted page constructions, not disk reads. `peak_page_bytes`
  counts retained weighted arrays plus any cached immutable pages, excluding the fixed
  bounds allocation. `peak_bytes` is the raw cache peak before eviction.
* This is a retained payload budget, not an RSS limit. One active oversized tile/page,
  transient arrays and object overhead are outside it. So are query labels, queue entries,
  per-tile heaps and a u32 index per local edge in swept tiles. `max_states` caps distinct
  discovered labels including start copies (not just settled states); exceeding it raises
  `SearchLimitError`, never a partial answer. `route.states` counts those labels. A cheaper
  arrival at a ghost slot that already has a label replaces that label (as a core node's does)
  and is not counted again (review 2 WP-A, below).
* One instance per worker, immutable package and parameters; one local clock minute per
  query. Standard `car@1` only. Inherits `TileRouter.snap` and its candidate/tie rules.
  Inspect `TileSnap.tie` separately;
  it cannot flag every candidate-set difference. Equal-cost routes may resolve to different
  legal paths and thus different distances or ETAs. No alternatives, guidance, truck profile,
  hierarchy or national performance claim. Sweeps can repeat; tile selection scans the tile
  frontier and adverse graphs or very small budgets can still cause repeated reads.

## Optional prepared mode

```python
from opennav.tiles.native_pages import prepare_pages

store = TileStore('pkg')
prepare_pages(store, 'query-pages')  # once, into a new directory
router = NativeTileRouter(store, pages='query-pages', cache_bytes=32_000_000)
```

Preparation streams SHA-checked tiles, storing topology, free times, traffic inputs,
edge keys/lengths and separate dictionaries of routing and real turn costs. Rebuild
for any package, profile or cost-model change. The index binds the package manifest
hash and `Params`, and checks each binary page when read. Like the source manifest,
these checks detect corruption, not malicious replacement of both data and index.
Only snapping still needs raw tiles unless spatial blocks are prepared. `CostModel.edge_times` reweights pages at the
query minute before clamping arcs. Endpoint and ETA lookups share that query's LRU.
Spare page budget holds a second LRU of checked, immutable page views across queries.
Each is charged its entire encoded size, including header and padding. Weighted copies
take priority and never survive the query. `prepared.reads` and `prepared.bytes_read`
count logical binary page reads, separate from raw cache stats, index and bounds startup
I/O. `prepared.hits` and `prepared.evictions` describe the immutable LRU only.

For small packages preparation also builds a reverse directed lower-bound graph.
Incoming ghost slots are grouped within each tile by 0.01-degree cells (0.005 with
`prepare_pages(..., fine_bounds=True)`, trading preparation and space for tighter bounds).
Multi-source
Dijkstra on the tile's legal turns takes the cheapest crossing between each pair of
groups. We use free times where traffic can only increase cost, otherwise the traffic
clip floor (upper clip for negative free times). At query time, reverse Dijkstra on each
target page prices the last leg from each incoming ghost to any local target edge with
the actual clamped minute weights. The positive endpoint offset arc is omitted. The
minimum per group seeds a synthetic source on the reverse graph. A walk may leave a
target tile and re-enter: only its **last** entry must pay this local leg; earlier
visits can use ordinary crossings. Every legal continuation has such a decomposition,
and each group crossing is no dearer than the actual crossing. Switching
between entrances for free can only weaken the bound. No group crossing is used as a
route. Rust tests target completion **before** applying any bound to the next tile.
It keeps the minimum bounded priority of all queued arrivals per tile, drains in
ordinary cost order, and still reopens strict improvements. The bound alone gets
relative slack of 1e-5 for floating summation (even 2^32 positive f64 additions have
relative error below 5e-7); actual costs and comparisons use unchanged weights.

The graph is omitted above 8,192 tiles, 250,000 ghosts, 8,192 groups or 500,000
group arcs. If absent or too large for the page budget the worker uses unbounded-
direction sweeps with the same exact pages. Otherwise its encoded bytes are charged
against the page budget; query scratch includes one f64 per ghost plus temporary
reverse-search arrays for the augmented graph and one target tile. No resident full
road network or precomputed minute matrix. Existing sidecars benefit without rebuilding.

**Larger packages.** These defaults suit a metro (BOUND_LIMITS in `native_pages.py`). A multi-state package has
far more ghosts (635,347 at 1,667 tiles), so the bound graph is skipped by default. To keep it, pass a coarser
cell and higher limits:
`prepare_pages(..., bounds_cell_deg=0.05, bounds_limits=dict(max_tiles=100_000, max_ghosts=5_000_000,
max_groups=300_000, max_arcs=30_000_000))`. A coarser cell only loosens the bound: it stays a valid lower bound,
and routes stay exact (tested). The returned stats report `bound_groups`, `bound_arcs` and `bounds_skipped`
(with the reason). `prepare_bounds(store, pages, cell_deg=...)` recomputes only `bounds.bin` (and `landmarks.bin`)
of an existing v1 or v2 sidecar, from its transit cores, and can make the bound tighter (next section but one). It
rewrites the index, so run it offline with no router open. `prepare_pages(..., workers=N)` and
`prepare_bounds(..., workers=N)` spread the per-tile work (pages, snap blocks, bound groups and arcs, transit
cores) over N spawned processes. Results are written in tile order, so the sidecar is byte-identical to
`workers=1` (tested). Measurements at that scale are in [docs/multistate-results.md](../docs/multistate-results.md).

### Optional spatial snap blocks

Use `prepare_pages(store, directory, fine_bounds=True, snap_index=True)` for repeated
coordinate queries. Preparation adds `snap.bin` (format v2 since WP3, index key `snap_blocks_v2`) in the
same checked pass over source tiles. It packs about 128 directed edges per block by geographic proximity.
A block stores each piece's polyline once, with the directed edges that use it (one of them may run it
backwards, checked bit for bit). Nothing densified is stored. Each tile has a binary directory of block
bounds, locations and SHA-256 digests, and the index holds each directory's digest.

Snapping over v2 runs entirely in Rust (`native/src/snap.rs`), one call per snap through `ctypes.CDLL`, so
the GIL is released. It rebuilds the oracle's densified vertices on the fly and repeats the Python
reference's arithmetic operation for operation: `np.hypot`, sequential `np.cumsum`, `np.linspace`,
`np.interp` (with numpy's NaN fallback), numpy's pairwise sums, CPython's float floor division, and no
fused multiply-add. When a library is first loaded, a self-check compares its densify, projection and box
distances with numpy bit for bit. It also detects whether numpy's `interp` was compiled with FMA
contraction, as on some arm64 builds. If a single bit differs, it refuses to snap (`TileMismatchError`).
Directories and blocks are SHA-256 checked on every read (SHA-NI when the CPU has it). They are kept in a
byte-bounded LRU of at most 8 MB (`SNAP_CACHE_MAX_BYTES`); the rest of the raw-tile share of the budget goes
to the page LRU. On Linux, read pages are dropped from the page cache, as `fileio.BoundedReader` does.

The index changes how vertices are fetched, not how a snap is selected. The cutoff
is global across tiles, with equal-distance vertices retained for tie handling.
Highway/link filtering comes **after** selecting the 64 nearest vertices, not before.
Pruning by box lower bounds is conservative: tiles, blocks and pieces are skipped only when clearly
beyond the current 64th distance. The same 5 cm hysteresis, piece selection, tie flag and
fractional projections apply. The optional `snap-order.json` and rank files are written from the
original graph with `write_snap_order(graph, root)`, or by `build-streaming --snap-order` without the graph (same
bytes, docs/tile-usage.md); ranks are looked up only for the
candidate owners, through the existing 4 MB rank LRU. Without ranks, ties use deterministic edge-key
order. The existing radius limit and potential ambiguity at a tied 64th vertex still apply.

Sidecars with v1 blocks (`snap_blocks_v1`, densified vertices stored) are still read, by the Python
reader. A reader older than v2 finds no v1 key in a v2 index and snaps from raw tiles instead, which is
correct but slower. Measurements: [docs/snap-v2.md](../docs/snap-v2.md).

### Optional exact affine transit cores (`transit.bin`)

Use `prepare_pages(store, directory, fine_bounds=True, snap_index=True, transit_core=True)`
to add `transit.bin`, a checked per-tile disk-backed hierarchy that stays **100% exact
across arbitrary mixed departure minutes and `traffic=False`** without a resident monolith:

* Because `CostModel.peak` depends only on `(weekday >= 5, hour, minute)` (plus `traffic=False`),
  the traffic scalars $(\alpha, \beta) = (\text{am} + \text{pm}, \text{am} - \text{pm})$ take
  at most 2,881 exact values. Preparation computes their exact 2D convex hull $H$ and streams
  each prepared tile through Rust (`opennav_tiles_build_transit_v1`) to:
  1. Compute exact per-edge $[f_{\min}, f_{\max}]$ and per-arc $[w_{\min}, w_{\max}]$ over $H$.
  2. Prune every interior edge and arc that can never lie on any portal-to-portal shortest path
     crossing the tile at any minute ($d_{\min}(g, e) + d_{\min}(e, x) > d_{\max}(g, x)$).
  3. Verify every surviving transit edge and arc is strictly inside the `[0.8, 4.0]` traffic clip
     and above the `1e-6` arc clamp across all of $H$; any tile with a clipped/clamped transit
     edge safely falls back to its full page in `pages.bin`.
  4. Contract low-fill interior transit nodes into exact affine shortcuts
     $w(\alpha, \beta) = c_0 + c_\alpha \alpha + c_\beta \beta$ (pruning only strictly dominated
     parallel arcs over $H$) while recording a compact binary contraction tree for exact unpacking.
* **Build cost (WP4.1).**
  * **Static tiles.** On a tile without traffic (`w_min == w_max` for every arc), step 2's $d_{\max}(g, x)$ and
    $d_{\min}(g, e)$ searches use the same weights from the same ghost. So one search
    (`dijkstra_targets_then_limit`) settles the exits, then carries on to the limit that the second search would
    use. Settled Dijkstra distances do not depend on where a search stops, so the tables, and the core, are bit
    for bit the same.
    * `cargo test merged_static_search_matches_the_two_searches_bit_for_bit` checks this on 300 random graphs,
      with ties.
    * On a sample of real tiles (`ms2`, every 5th tile, 334 tiles), the cores are identical to the old build,
      byte for byte.
    * Transit-build CPU is **−10.3 %** overall: −14.2 % on the 264 static tiles, unchanged on the others. The
      review estimated −33 %. The rest of the build (the reverse exit searches, the usefulness test, contraction)
      is not touched.
    * Urban Atlanta (`atl2`) has few static tiles, so it shows no gain (A/B ratio 1.015 / 1.037).
  * **One pass with bounds.** With bounds, `prepare_pages(..., transit_core=True)` builds the bound graph and the
    transit cores in **one pass over `pages.bin`** (`_overlay_and_transit`). Each page is read and checked once
    instead of twice.
    * The files are byte-identical to two passes (`tests/test_prepare_onepass.py`: 1 and 2 workers, and with the
      bound graph dropped part-way at `max_arcs`; `atl2`: every file has the same SHA-256).
    * Pages read on `atl2` fell from 154 to 77 MB.
    * Nationally this saves one full read of `pages.bin` (about 12 GB in v1). That is an I/O and checksum saving
      of minutes, not hours, because the build is dominated by transit-core CPU.
* Each contracted tile writes two individually SHA-256-checked chunks to `transit.bin`: a small
  search-only core chunk (`arc_off`, `arc_out`, `c0/ca/cb`, exits) and a compact `uint16`-indexed
  unpack chunk (`root_tree`, `tree_left/right`, leaf edge/ETA ids, transit edge metadata). Both
  share the bounded `page_budget` LRU alongside `pages.bin` (`peak_page_bytes <= page_budget`,
  including `cache_bytes=0`).
* At query time, the v2 Rust kernel (`opennav_tiles_v2_*`) runs one local reverse Dijkstra on
  each target tile (reweighted in Rust with zero column copies), solves the `bounds.bin` reverse
  overlay in Rust (`BoundsGraph`), runs one local forward Dijkstra on each origin tile (preserving
  the start-copy trick for same-edge return loops), and sweeps intermediate tiles using only their
  immutable search cores (evaluating $c_0 + \alpha c_\alpha + \beta c_\beta$ inline with zero
  per-query reweighting). Winning intermediate shortcuts are unpacked directly from their unpack
  chunks via `opennav_tiles_unpack_core_v1` without loading full intermediate tiles. Existing
  sidecars without `transit.bin` remain compatible and still use native reweighting, Rust bounds
  and endpoint sweeps.
* The bound solve is lazy in two ways, and neither changes the order in which tiles are swept.
  * Before any route is known, an arrival's bound is only *provisional*: the current floor of the
    bound heap, which is a valid lower bound. When a tile reaches the top of the tile heap with a
    provisional key, `next()` first settles the bound graph until that key is exact, then puts the
    tile back. So a tile is chosen only with an exact key.
  * Once a route is known, groups are settled only until the prune decision against it is
    decided.
  * The exit bound of a start tile and of a swept core (`min_rem`) is computed only when a route
    is known.
  * The bound and endpoint Dijkstras use an indexed 4-ary heap with decrease-key
    (`native/src/heap.rs`). It pops in the same (cost, id) order as the old lazily deleted
    binary heap (tested).
* Sweeps of tiles whose cores are already resident run in one native call:
  `opennav_tiles_v2_run_cores_v1` keeps sweeping while the next tile's core is in the
  `core_table` that `QueryPages` maintains.
* Unpacking a run of consecutive shortcut steps in one tile is one native call
  (`opennav_tiles_unpack_run_v1`). It applies the same per-edge time formula as the per-root
  Python path.

### Goal-directed bound settling (landmarks, `landmarks.bin`)

The bound graph is settled from the goal. Without help it settles every group closer to the goal than the route
is long: on a long multi-state trip, a disk of about 40,000 groups. With landmarks (ALT) it settles them in
`dist + pot` order instead, where `pot(g)` is a lower bound on the cost from the start tile's exits to `g`. Only
the corridor is settled: about 11,000 groups on the same trips, and 0.31 M bound arcs instead of 1.25 M.
Every settled distance is still exact: each tile key, prune and route is the same as without landmarks.

* **Data.** Preparation (or `prepare_landmarks(store, pages)` on an existing sidecar) writes `landmarks.bin`, a
  checked table of `LANDMARKS = 8` landmarks. Each group stores its distance from and to each landmark, as u32
  in 1/16 s on weights rounded down (`opennav_tiles_bounds_landmarks_build_v1`). The table names the SHA-256
  of the `bounds.bin` it was computed from. A router checks that digest, the table's shape and its own SHA-256
  before use, and fails closed on any mismatch. It costs 8 x 2 x 4 bytes per group: 4.4 MB for the 69,075
  groups of the multi-state package. The table is charged to the page budget with the bound graph.
* **Potential.** `pot(g) = max_l max(d(L_l, g) - max_o d(L_l, o), min_o d(o, L_l) - d(g, L_l)) / 16` over the
  landmarks `L_l` and the origin groups `o`. The origin groups are the groups the first start tile's exits lead
  to. The landmark distances are integers on rounded-down weights, so `pot` is consistent on the real weights.
  So a settled distance is exact, and an unsettled group has a distance of at least `floor - pot(g)`. Every use
  of that bound rounds down (`sub_down`). `transit.rs::landmark_astar_settles_exact_distances` checks settled
  distances bit for bit against Dijkstra on random graphs, including tiny weights and unreachable groups.
* **Keys.** `resolve_tile` bounds an open arrival `(c, g)` by `max(c, (floor + min(c - pot)) (1 - slack))`. A
  tile is still chosen only on an exact key, so tiles are swept in the same order. A sweep's exit bound
  (`exit_bound`, used only to stop sweeping a tile once nothing in it can beat the best route) does not settle
  under landmarks. It returns the smallest settled exit or `floor - max pot`, a valid but looser bound.
  Settling on to decide it took the bound search well past the route's cost: about 24,000 extra groups per
  long trip. So a sweep may keep a few more labels (`states`) that cannot complete under the best route. Paths,
  costs, ETAs and swept tiles are unchanged (tested against the sidecar without landmarks).
* **Off.** A sidecar without `landmarks.bin`, or a router whose budget cannot hold it, settles in plain Dijkstra
  order exactly as before.

### Tighter bounds: highway groups and traffic deltas (`prepare_bounds`, review 2 WP-B)

`prepare_pages` still builds the free-flow page bound described above. `prepare_bounds` rebuilds it from the
**transit cores** instead, and can make it tighter in two ways. Both keep every arc a lower bound, so routes stay
optimal and, on every measured trip, bit-identical (docs/multistate-results.md section 16).

* **From the cores.** A tile's exact affine core has the same ghost-to-exit distances as its page; that is what
  makes it exact. It has about a tenth of the arcs, and it exists in v1 and v2 sidecars. So `prepare_bounds` reads
  the package tiles (for ghost positions and classes) and the checked core chunks, never the pages, except for a
  tile with no core: that one falls back to its v1 page, or its v2 page and detail blocks (`compact.expand_page`).
  At equal settings the core bound equals the page bound within 2.7e-15 relative (ms2, every arc). On ms2 it takes
  about 20 s with 4 workers. The result is byte-identical for any worker count and for a v1 sidecar and its v2
  conversion (`tests/test_native_bounds.py`).
* **Highway groups** (`major_cell_deg`, CLI `--major-cell`). A cell's group arc is the minimum over its ghosts, so
  a residential entrance in the same 0.02-degree cell as an Interstate ramp inherits the Interstate's bound.
  With `major_cell_deg`, motorway and trunk ghosts (`cls <= 1`) get groups of their own, keyed by class on that
  finer grid. Other ghosts keep the cell grouping. Without it the grouping is the old one, bit for bit.
* **Traffic deltas** (`traffic=True`, the default; `--no-traffic` turns them off). For a tile with an affine core,
  the bound stores the free-flow distance `F(0)`, and for flagged source groups also the deltas
  `d1 = F(V1) - F(0)` and `d2 = F(V2) - F(0)`. Here `V1` and `V2` are the `(alpha, beta)` of the weekday AM and PM
  peak minutes (`bounds_prep.traffic_triangle`). A query at a traffic minute `p` uses
  `w + l1 d1 + l2 d2`, where `(l1, l2) = lambda(p)` comes from `opennav_tiles_v2_set_traffic_v1`. A query without
  traffic uses `w`, as before.
  - **Why it is a lower bound.**
    - *Affine on the hull.* A core exists only where every arc weight is exactly `c0 + alpha ca + beta cb` over
      the traffic hull `H`, with no clip or clamp active. So `F(p)`, the minimum over in-tile paths, is concave
      on `H`. Off `H` (clamped factors, the `1e-6` floor) it need not be, which is why `V1`, `V2` are hull points
      and not arbitrary corners.
    - *Inside the triangle `0, V1, V2`*, Jensen gives `F(p) >= F(0) + l1 (F(V1) - F(0)) + l2 (F(V2) - F(0))` with
      the barycentric `l`.
    - *Outside it.* Every traffic point lies in the cone `C = {da >= dir_weight |db|}`, since am, pm >= 0. On `C`
      each core arc is nondecreasing if `|cb| <= dir_weight ca`, which preparation checks per tile (otherwise the
      tile gets no deltas, and its free arc is the minimum over the hull's vertices). So `F(p) >= F(q)` for any
      `q` in `p - C`, and `lambda` takes the largest `t V1` or `t V2`, or the triangle point, that `p` dominates.
    - *Rounding.* `l` is shrunk by `1 - 1e-9`, deltas are stored as rounded-down f32 and are >= 0, and the tile
      key keeps its `1e-5` relative slack.
  - **Landmarks stay valid.** The deltas are >= 0, so traffic weights never undercut the free-flow weights the
    landmark table is built on, and the potential stays consistent.
  - **Tests.** `tests/test_native_bounds.py` checks every stored arc against the exact portal distances of the
    full page, re-weighted at 41 departures (every 40 minutes of a Wednesday, the peaks, a Saturday and a Sunday)
    and at free flow. It fails if the deltas are scaled by 1.3. It also checks `lambda` at every minute of a
    weekday and a weekend day, routes against free-flow bounds
    and the oracle, and that corrupt traffic columns fail closed.
* **Format.** Additive. `bounds.bin` gains a header key `traffic = {v: [V1, V2], dir_weight, arcs}` and three
  columns: `group_traffic` (u8 per group: does this source group have deltas), and `d1`, `d2` (f32, one per arc
  whose source group is flagged, in CSR order). The index records `bounds_grouping` (cell, major cell and class,
  traffic, `source: transit-core`). A router fails closed on inconsistent traffic columns. A `bounds.bin` without
  them is a free-flow bound, as before. Memory: the Rust graph adds 1 byte per group, 8 bytes per traffic arc and
  4 bytes per row offset.
* **Not done.** Directed reachability flags per bound group: the weak components of `components.bin` already
  reject unreachable trips before search, and a directed giant-SCC flag would only add an exact early exit for
  `island_out`-type trips, which are rare and already cheap since WP1.2.

### Weak components: unreachable trips fail before they search (`components.bin`, WP1.2)

A trip from or to a small road island has no route, but without help the search only learns that by running
out: an `island_out` trip settles the bound graph until it is exhausted, and an `island_in` trip sweeps the
main component until no tile is left below infinity (on the multi-state package, up to 1.3 s and 36 MB of reads
for one trip). Coarse bound groups (one per 0.02 degree cell) merge ghosts from different road components, so
a component id per bound group (the review's proposal) cannot catch `island_in`.

* **Data.** `components.bin` holds the weak components of the search graph itself. Its nodes are edges and ghost
  slots; its links are exactly the moves the search makes: a turn (`arc_off`/`arc_out`, slot to local edge)
  and an edge's arrival at its head slot (`dst_tile`/`dst_slot`, in its own tile or as a ghost of the next).
  The largest component is 0. Per tile the file stores the component of the tile's largest local part and a
  sorted list of the other edges whose component differs. On the multi-state package (25 M edges): 7,680
  components, 39,113 listed edges, 333 KB, held in memory.
* **Exact.** Every route is a chain of those links, so it never leaves its component. If no start edge
  shares a component with a target edge, `NativeTileRouter.search` raises the same `SnapError('no route
  found ...')` the search would, before it reads a page. Links with infinite cost are kept, which only merges
  components. A trip that used to hit the state limit while searching for an unreachable target now reports
  `no_route`, which is what it is.
* **Writing it.** `prepare_pages` writes it by default (`components=False` to skip); for an existing sidecar,
  `prepare_components(store, pages)` (CLI: `python -m benchmarks.multistate components PKG PAGES`) reads every
  package tile once (28 s with 3 workers on the multi-state package). `compact` writes it into `V1` first and
  hard-links it. It is optional and additive: an older reader ignores the index key, and a sidecar without it
  searches as before. The index lists it with its SHA-256; a listed but missing or altered file fails closed.

### Search state reused between queries (`opennav_tiles_v2_reset_v1`, WP1.3)

`QueryV2` is also a workspace. `opennav_tiles_v2_reset_v1(handle, ...)` starts the next query on an existing
handle: it is the same state as a freshly created one, but it undoes only what the last query touched. Tiles,
bound groups and landmark potentials that a query changes are listed as they change, and only those are reset.
So a query no longer allocates and zeroes a work entry per tile and four arrays per bound group (`17 + 8` bytes
per group: about 1.7 MB per trip here, about 11 MB nationally). Storage beyond a keep limit (4 MB of labels)
is released at the next reset, so one huge query does not pin its peak.

* One handle per thread (`NativeTileRouter` keeps one per thread in a `threading.local`). The bound graph is
  shared read-only by any number of handles.
* A handle is reused after success, `no_route` and `SearchLimitError`. After any other error it is freed.
* The ledger's `scratch` line is the handle's current size after each query (until the next reset trims it),
  not a high-water mark; `peak_scratch_bytes` keeps the high-water mark.
* Labels are 32 bytes (48 before): the parent's kind and the ghost flag share one byte, and a start-exit parent
  is an index into a side table. `resolve_tile` uses the per-group epoch marks instead of a hash map.
* **Exact to the label.** With f64 bound weights, all 2,395 routable multi-state trips give the same paths,
  costs, ETAs, label counts (`states`) and expansions as before. `tests/test_native_wp1.py` checks a reused
  handle against a fresh one per query, with limit and no-route failures in between.

### One bound-graph copy, rounded-down f32 weights (WP1.1)

The router used to keep `bounds.bin` twice: Python's decoded buffer (and a SciPy matrix over it), plus the Rust
`BoundsGraph` copy. Now the Rust graph is the only copy when the library has the v2 kernel. The Python arrays
are kept only for the legacy solver of a library without it.

* **f32 weights.** The Rust graph stores each weight as the largest `f32` not above it
  (`opennav_tiles_bounds_graph_new_v2`, flag 1). A smaller weight is still a lower bound, so every bound stays
  valid and every route stays optimal. The landmark table was built on `floor(16 w) / 16`; the graph keeps f64
  if some weight's f32 floor would fall below that (only possible above 2^20 s), so the potential stays
  consistent. Landmarks are always built on the stored f64 weights. `OPENNAV_BOUND_WEIGHTS=f64` turns it off.
  - Weaker bounds can only change which labels are kept, not the cost of the route found. Which of two
    *exactly* equal-cost routes is found can in principle depend on tile order. That is why identity is measured,
    not assumed: 2,395 of 2,395 multi-state routes identical (path, cost, distance, ETA). 3 long trips keep 1-23
    more labels.
  - Memory: 23.7 MB for the multi-state graph and its landmarks, against about 61 MB before (Python 28.4 + Rust
    28.1 + landmarks 4.4).
* **No silent drop.** A `bounds.bin` (or `landmarks.bin`) larger than the page budget is still skipped, but
  with a `RuntimeWarning` and the reason in `QueryPages.bounds_skipped` / `landmarks_skipped`. With
  `OPENNAV_REQUIRE_BOUNDS=1` it raises `TileError`. Routes are unchanged without bounds, but long trips cost
  several times more CPU.
* `QueryPages.bound_memory_bytes` is the graph's real size (`opennav_tiles_bounds_graph_bytes_v1`), and the
  ledger's `overlay` line uses it. Since review 2 WP-A the page budget is charged this size too (it was charged
  `bounds.bin` plus `landmarks.bin`, which counted f64 weights the graph does not keep: 32.8 MB against 24.1 MB
  on the multi-state package). Loading still needs the file to fit the budget, because the decoded file is held
  while the graph is built.

### Slab labels and one label per ghost slot (review 2 WP-A)

* **Slabs.** `QueryV2` keeps labels in fixed slabs of 16,384 labels (512 KiB). Growth adds a slab and never
  moves the others. A `Vec` doubled instead: it held up to 2x the labels it used, and crossing 2^22 labels it
  briefly held the old and the new block together (134 + 268 MB; on Windows the commit is charged for both,
  which is the 201 MB allocation that failed in national run A). The next query frees every slab beyond the
  first eight (4 MB). `scratch_bytes` counts the slabs exactly.
* **Ghost labels in place.** `arrive_at_ghost` used to push a new label (and count a state) for every cheaper
  arrival at a ghost slot it had seen; the dearer label stayed, and its queue entry was still expanded. Now the
  slot's label is overwritten, as `sweep_core` does for core nodes, and the old queue entry no longer matches
  the label's cost, so it is skipped. Such an expansion could change nothing: the cheaper arrival is in the same
  tile queue and pops first, so every relaxation of the dearer one fails the `ncost >= label` test.
* **Ties are kept.** Labels are numbered differently once ghosts are reused, and tile queues broke cost ties by
  label number. Queue entries now carry the label's creation number counting every ghost improvement as a
  creation (`QItem.seq`; for an in-place core update, the label's index plus the improvements before it, found
  by binary search in `ghost_reuses`). So the pop order is exactly the previous one. On the 2,400 multi-state
  G7a trips and 40 coast-to-coast trips, paths, costs, distances, ETAs and every kernel counter except labels,
  states and expansions are identical, and on every trip `states_before = states_after + ghost_reuses`
  (counter 8 of `opennav_tiles_v2_stats_v1`).

### Threads: GIL released, thread routers (WP1.4, the API for WP2.2)

The tiled library is loaded with `ctypes.CDLL`, so every native call releases the GIL. Before, it was loaded with
`PyDLL`, so a thread inside the kernel blocked every other thread. The snap entry points already used `CDLL`
(`snap_pages.py`). The rules that make this safe:

- **The library never calls back into Python.** It holds no global or `static` state. `snap.rs` keeps its state
  behind a `Mutex` per handle.
- **A `NativeTileRouter` is used by one thread at a time.**
  - `route`, `snap` and `search` take the router's `RLock`. A second thread waits; it never corrupts.
  - Every buffer a native call reads is owned by that router: decoded pages, transit cores and the `core_table`
    pointers, unpack and run buffers, and the `QueryV2` workspace. So no other thread can evict a page while the
    kernel reads it.
- **What threads share is immutable after load.**
  - Shared: the Rust `BoundsGraph` with its landmark table (`QueryV2` holds a `*const`; only
    `set_landmarks` writes, and only at load), the weak component table, and the `TileStore`, whose reads are
    whole-file and stateless.
  - **API:** `NativeTileRouter.thread_router(cache_bytes=None, **overrides)` returns a router for another thread.
    It has the same package, sidecar, parameters and options, and it shares the owner's bound graph,
    landmarks and components. It gets its own page, transit, snap and tile caches and its own workspace.
    - `cache_bytes` budgets only those caches; the shared graph is charged once, to the owner (ledger line
      `overlay`).
    - A thread router keeps the owner's `QueryPages` alive, so the owner can be dropped first.
    - `NativeTileRouter(..., share=other)` is the same constructor. It refuses another store, sidecar or
      parameter set.
- **Shared page cache (WP2.2):** `thread_router(shared_cache=True)` (or `NativeTileRouter(..., share=owner,
  shared_cache=True)`) uses the owner's `PageCache` (`opennav/tiles/native_pages.py`): decoded pages, search
  cores, v1 unpack chunks, detail and unpack blocks in one LRU with one budget. With snap.bin v2 it also uses
  the owner's snap LRU (review 2 WP-C: `opennav_snap_v2_open_shared`, one budget and one copy of each block;
  scratch and read counters stay per reader). A thread router's own LRUs (a v1 snap LRU, the raw tile cache, if
  any) are taken out of that budget while it lives, so all routers together stay within the owner's
  `cache_bytes`. Without `shared_cache`, each thread router has its own LRU and budget, as before.
  - It is Python with one `RLock`, held for bookkeeping only. File reads, SHA-256 and decoding run outside it
    and release the GIL, so two threads read different pieces at once. If both miss the same piece, the
    second admission keeps the first copy (`PageCache.duplicate_reads`).
  - The budget covers the cache plus every live query's own bytes (weighted pages, and decoded pages it holds
    that the cache does not). Every live query's pages are pinned against eviction by any thread.
  - **Core tables stay per router.** `opennav_tiles_v2_run_cores_v1` reads a router's `core_table` with the GIL
    released. Each `QueryPages` enters only cores it holds a Python reference to (`_core_refs`). When another
    thread evicts a core, it leaves this table at once if this router is outside native calls, and otherwise
    when the call returns (`QueryPages.native_cores`). So a native call never reads a freed core. The cost is
    one extra round trip the first time a router meets a core that another thread loaded.
  - Nothing else a native call reads can be freed by another thread: a query holds references to its pages,
    weights, cores and unpack blocks; workspaces, run buffers and snap handles are per router.
  - Eviction order: `OPENNAV_PAGE_EVICTION=pages-first` (default, unchanged), `lru` (the least recently
    used entry of either kind) or `segmented` (WP-E: a transit entry used again after its admission is
    protected, up to 80 % of the budget; the least recently used of the unpinned pages and unprotected transit
    entries goes first). None reads fewer bytes everywhere: see docs/multistate-results.md sections 13 and 17.
- **Counters:** `fileio.STATS` / `BY_FILE` and the `Ledger` are updated under locks (thread-safe since WP2.2).
  Per-`QueryPages` counters (`reads`, `hits`, `evictions`, ...) are one thread's own.

**Measured** (`python -m benchmarks.multistate threads ms2-pkg <v2 sidecar> g7a-trips.csv OUT --threads 1 2
--limit 600`, 150 MB per router, shared Windows host, two runs each). Every run's outcomes were identical to
the one-thread run, bit for bit:

| Library | 1 thread wall / CPU | 2 threads wall / CPU | Speed-up |
|---|---|---|---|
| `CDLL` (this change) | 22.0 / 21.4 s; 21.1 / 21.0 s | 14.1 / 22.3 s; 14.4 / 22.2 s | **1.50x** |
| `PyDLL` (before) | 22.0 / 21.5 s; 21.3 / 21.0 s | 21.6 / 23.7 s; 21.9 / 23.8 s | 1.00x |

About a third of a trip's CPU still runs under the GIL in Python: snapping with v1 snap blocks, page and
endpoint bookkeeping, and unpacking glue. That is why two threads give 1.5x, not 2x. WP2.2 can use about
`1 / (0.35 + 0.65 / N)` as a ceiling until more of that moves native. That is an estimate from these two
points, not measured beyond 2 threads.

### Compact sidecar (format v2)

`opennav.tiles.compact.convert_sidecar(store, v1_pages, v2_pages)` (CLI: `python -m benchmarks.multistate
compact PKG V1 V2`, which also writes landmarks into `V1` first) writes the same search data in smaller checked
pieces. A query then reads only the pieces it uses. Every value is kept bit for bit, so routes, costs and ETAs
are identical to v1 (tested). The bound graph, landmarks and snap blocks are hard-linked from `V1`.

* **Pages** (`pages.bin`). Integer columns are narrowed where the values fit: `arc_off` u32; `arc_out`,
  `dst_tile` and `dst_slot` u16, with `0xFFFF` for NONE. Some tiles have no traffic: every `urban` is 0, so every
  edge time is its free time. They drop `cls`, `urban`, `inbound` and `dist_core_km`, and are reweighted as
  free flow, which gives the same bits (`1 + cw x 0 x f == 1`).
* **Edge details** (`details.bin`). Edge keys and lengths move into checked blocks of 1,024 edges. Only
  endpoints and path edges in endpoint tiles need them. A page's block directory (offsets, SHA-256 per block)
  is part of the page and is covered by the page's own digest. `DetailColumn` loads blocks on first index.
* **Search cores.** Cores of tiles without traffic drop `ca` and `cb`. Both are all zero, so the kernel sweeps
  `c0` alone (null pointers in `CorePage`), the same bits as `c0 + a x 0 + b x 0`. The unused `orig_local`
  goes too.
* **Unpack blocks** (`transit.bin`). Each core arc (root) is flattened into its transit edges in path order.
  Consecutive roots are cut into blocks of about 8 KB, and each block carries its own edge and ETA-turn tables.
  A path reads only the blocks of the arcs it uses. The block directory (first root, offset, size, SHA-256 per
  block) is part of the core chunk, which is checked against the index. A path's blocks are read in coalesced
  runs and checked block by block. Then one `opennav_tiles_unpack_blocks_v1` call parses and bounds-checks
  every block (including its tile id) and expands all the path's roots. It uses the same time formula as
  `opennav_tiles_unpack_run_v1`.
* **Budget.** Detail and unpack blocks share the transit LRU and are charged their size. A compact page's
  widened copies (u32/i64 columns for the kernel) are query-local and charged with its weights.
* **Needs** the native library with `opennav_tiles_unpack_blocks_v1`. A v1 reader refuses a v2 sidecar
  (format mismatch), and a v2 sidecar without that library raises `TileMismatchError`. `prepare_bounds` needs
  a v1 sidecar (it reads the traffic columns). Re-prepare or re-convert after changing bounds.

### Native chunk store and format v3 search cores (review 2 WP-C)

With a compact sidecar, the kernel reads search cores, unpack blocks and detail blocks itself
(`native/src/chunks.rs`), instead of Python reading, checking and decoding them and handing pointers over.
`OPENNAV_NATIVE_CHUNKS=0` turns it off (Python readers, v2 only); it is on by default when the library has it.

- **One store per page cache** (`NativeChunks`, in `PageCache.native`), shared by the thread routers on that
  cache. It holds the open `transit.bin` / `details.bin`, a table of each tile's core entry and block span, and
  a byte-bounded LRU of checked, parsed pieces behind one `Mutex`. Reads (`pread`, then the platform's
  read-and-drop policy as `fileio`), SHA-256 and parsing run outside the lock with the GIL released. Two
  threads that miss the same piece both read it; the second admission keeps the first copy (`duplicates`).
- **Fail closed, as before.** Every piece is checked against its digest before use: a core against the index,
  a block against its core's (or page's) directory. A mismatch, a short read or a malformed header returns
  `CHUNK_ERROR`, raised as `TileIntegrityError` with the Python readers' messages.
- **One budget.** Python publishes the bytes it holds outside the store (decoded pages, the Python LRU, every
  live query's own bytes) and whether, by the eviction order, a page would go first. The store admits a piece
  only within the rest of the budget. When room must come from Python's side (a page first under
  `pages-first`, or only from the query's own weighted pages), the call returns `NEED_ROOM`; Python makes room
  (`PageCache.admit`) and repeats the call once with `force`. `PageCache.trim` evicts from both sides in the
  policy's order, so `OPENNAV_PAGE_EVICTION` and the budget mean what they did. The store implements
  `pages-first` and `lru`. Under the opt-in `segmented` order (WP-E), compact v2 sidecars use the Python readers,
  which implement it, and a v3 sidecar refuses to open (`TileMismatchError`). Porting `segmented` to the store is
  not done.
- **Kernel calls.** `opennav_tiles_v2_run_store_v1` sweeps while the next tile has a core, loading missing cores
  itself, so a run of core tiles is one call. `opennav_chunks_unpack_v1` expands every core step of a path in
  one call (reading its blocks in runs of up to 256 KiB). `opennav_chunks_details_v1` reads an endpoint
  tile's detail blocks.
- **Counters.** Each `QueryPages` has a `ChunkCtx` with its reads, bytes, hits and evictions; the
  `transit_*` and `detail_*` counters include them, and `flush_io` adds the bytes to `fileio` (`BY_FILE`
  `transit.bin` / `details.bin`) after every search, so logical reads are complete. Native snap.bin v2 reads
  are added the same way after every snap (they were missing from `file_io_routing` before).

**Format v3** (`native-car-pages-v3`, index key `transit_core_v3`) is v2 with binary search cores
(`compact.encode_core_v3`). Pages, detail blocks and unpack blocks are v2's, byte for byte:

| Offset | Field |
|---|---|
| 0 | `b"ONC3"`, version u16 = 1, flags u16 (bit 0: `ca`/`cb` present; bit 1: u16 ids) |
| 8 | tile, orig_edges, core_edges, ghosts, core_arcs, n_blocks (u32 each) |
| 32 | `c0` f64[arcs]; `ca`, `cb` f64[arcs] if affine; `arc_off` u32[slots + 1]; `ub_root` u32[n + 1]; `ub_off` u32[n + 1], relative to the tile's first block; `arc_out`, `dst_tile`, `dst_slot` as u16 (`0xFFFF` = NONE) or u32; `ub_sha` u8[32 n] |

Every array starts at a multiple of 8 and the chunk length must match the header exactly. The JSON header,
the i64 offsets and the absolute u64 block offsets of v2 go. On the multi-state package all 1,667 cores fit u16
ids, and the cores take 53.5 MB instead of 67.9 MB (−21 %). `compact.upgrade_sidecar(store, v2, v3)` writes a v3
sidecar from a v2 one (only `transit.bin` is new; the other files are hard-linked); v2 sidecars stay readable.
v3 needs the chunk store: without it, opening one raises `TileMismatchError`.

## Offline Atlanta smoke measurement

Use a new scratch directory and an existing local Atlanta `graph.pkl`. Run each line in
a fresh process. The native phase uses only the saved trips, package and oracle signatures.
The benchmark expects routable trips and fails on a routing error. It does not silently
drop failures. Comparisons require identical directed path hashes plus cost, metres and
seconds within 1e-9 relative or 1e-6 absolute tolerance. The oracle also replays the exact
tile snaps outside its timed run to distinguish search errors from snap differences.
Regenerate the oracle after upgrading: the benchmark now records and compares the
independently snapped coordinates, distance, ordered keys and fractions exactly.
Ordered packages require oracle results and fail on **either** an independent endpoint
or route discrepancy. A replay-input or matched-route mismatch always fails. The
report includes `snap_order_loaded`, `snap_order_resident` and `snap_index_loaded`.

```powershell
python -m benchmarks.native_tiles_atlanta build native/target/tile-sweep/atlanta-bench --rows 12
python -m benchmarks.native_tiles_atlanta oracle native/target/tile-sweep/atlanta-bench
$pkg = 'native/target/tile-sweep/atlanta-bench'
$pages = 'native/target/tile-sweep/atlanta-pages'
python -m benchmarks.native_tiles_atlanta native $pkg --cache-bytes 32000000 --profile
python -m benchmarks.native_tiles_atlanta prepare $pkg --pages $pages
python -m benchmarks.native_tiles_atlanta native $pkg --cache-bytes 32000000 --profile --pages $pages
```

### Reproduce ordered routes and a larger endpoint sample

```powershell
$pkg = 'native/target/tile-sweep/ordered'
$plain = 'native/target/tile-sweep/plain'
$fast = 'native/target/tile-sweep/spatial'
python -m benchmarks.native_tiles_atlanta build $pkg --seed 52 --rows 400
python -m benchmarks.native_tiles_atlanta oracle $pkg --limit 12
python -m benchmarks.native_tiles_atlanta oracle $pkg --snap-only
python -m benchmarks.native_tiles_atlanta prepare $pkg --pages $plain --fine-bounds
python -m benchmarks.native_tiles_atlanta prepare $pkg --pages $fast --fine-bounds --snap-index
foreach ($budget in 32000000,192000000) {
    foreach ($mode in $plain,$fast) {
        python -m benchmarks.native_tiles_atlanta native $pkg --pages $mode --cache-bytes $budget --limit 12
        python -m benchmarks.native_tiles_atlanta native $pkg --pages $mode --cache-bytes $budget --snap-only
    }
}
```

`--snap-only` uses a separate oracle file and treats a no-road result as an endpoint
outcome, not a dropped sample. Its latency percentiles are per pair; mismatch IDs are
zero-based endpoint positions. Route throughput includes both snaps and path unpacking
but not `load_s` (router setup, excluding interpreter launch and common imports).

### Exact affine transit cores + v2 native kernel (Atlanta seed 52)

Reproduce the ordered seed-52 before/after comparison (12-trip smoke and 26-trip routable prefix;
row 26 in seed 52 is genuinely unreachable in both the Python oracle and native router):

```powershell
$env:PATH = "$HOME\.cargo\bin;$env:PATH"
cargo build --offline --release --lib --manifest-path native/Cargo.toml --target-dir native/target/tile-sweep
$env:OPENNAV_TILE_LIBRARY = 'native/target/tile-sweep/release/opennav_shortcuts.dll'
$pkg = 'native/target/tile-sweep/ordered'
$base = 'native/target/tile-sweep/base'
$transit = 'native/target/tile-sweep/transit'
python -m benchmarks.native_tiles_atlanta build $pkg --seed 52 --rows 60
python -m benchmarks.native_tiles_atlanta oracle $pkg --limit 26
python -m benchmarks.native_tiles_atlanta prepare $pkg --pages $base --fine-bounds --snap-index
python -m benchmarks.native_tiles_atlanta prepare $pkg --pages $transit --fine-bounds --snap-index --transit-core
foreach ($limit in 12,26) {
    foreach ($budget in 32000000,192000000) {
        python -m benchmarks.native_tiles_atlanta native $pkg --pages $base --cache-bytes $budget --limit $limit
        python -m benchmarks.native_tiles_atlanta native $pkg --pages $transit --cache-bytes $budget --limit $limit
    }
}
```

Windows offline release build, seed 52 (distinct minutes starting 08:15, ordered snaps, fine
bounds, spatial snap blocks), single-process runs pinned to 2 CPUs. After numbers are column
medians over three interleaved fresh processes per configuration; Before (`87352f0`) was measured
on the same host and package (`bench-pkg`, 1 profiled run per budget). Decimal MB; peak is Windows
peak working set (non-qualifying; no national capacity claim from Windows).

#### 12 trips (seed 52, 08:15–08:26, including trips 1 and 11)

| Budget / configuration | Startup s | Query wall / CPU s | Snap s | Valid routes/h (incl. snaps) | p50 / p95 ms | Peak RSS MB | Expansions | Logical reads MB (page + transit + snap) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 32 MB / `87352f0` before | 1.75 | 1.084 / 0.953 | 0.164 | 39,862 | 81.2 / 143.2 | 124.9 | 1,807,034 | 129.40 (126.57 + 0 + 2.83) |
| 32 MB / v2 no transit | 1.24 | 0.861 / 0.844 | 0.095 | 50,161 | 62.6 / 127.2 | 132.2 | 1,915,317 | 125.78 (122.95 + 0 + 2.83) |
| **32 MB / v2 + transit core** | **1.28** | **0.332 / 0.312** | **0.102** | **129,954** | **25.6 / 35.0** | **121.4** | **285,165** | **44.80 (26.83 + 15.14 + 2.83)** |
| 192 MB / `87352f0` before | 1.47 | 0.842 / 0.813 | 0.132 | 51,302 | 64.3 / 110.8 | 170.7 | 1,807,034 | 56.39 (53.56 + 0 + 2.83) |
| 192 MB / v2 no transit | 1.30 | 0.737 / 0.719 | 0.097 | 58,655 | 53.4 / 99.7 | 167.7 | 1,915,317 | 56.39 (53.56 + 0 + 2.83) |
| **192 MB / v2 + transit core** | **1.16** | **0.276 / 0.281** | **0.082** | **156,791** | **21.8 / 29.6** | **133.2** | **285,165** | **36.26 (18.30 + 15.14 + 2.83)** |

#### 26 consecutive routable trips (seed 52, 08:15–08:40)

| Budget / configuration | Startup s | Query wall / CPU s | Snap s | Valid routes/h (incl. snaps) | p50 / p95 ms | Peak RSS MB | Expansions | Logical reads MB (page + transit + snap) | Evictions (page + transit) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 32 MB / v2 no transit | 1.15 | 2.380 / 2.297 | 0.171 | 39,329 | 63.0 / 252.7 | 151.0 | 4,835,160 | 505.35 (499.57 + 0 + 5.79) | 395 + 0 |
| **32 MB / v2 + transit core** | **1.19** | **0.581 / 0.547** | **0.161** | **161,179** | **21.6 / 30.0** | **127.8** | **742,549** | **89.94 (59.78 + 24.37 + 5.79)** | **47 + 25** |
| 192 MB / v2 no transit | 1.13 | 1.548 / 1.531 | 0.165 | 60,451 | 50.7 / 127.2 | 212.3 | 4,835,160 | 78.90 (73.11 + 0 + 5.79) | 0 + 0 |
| **192 MB / v2 + transit core** | **1.12** | **0.547 / 0.547** | **0.159** | **171,100** | **21.1 / 30.2** | **169.6** | **742,549** | **69.73 (41.46 + 22.48 + 5.79)** | **0 + 0** |

* **Exact parity**: 0 endpoint, route, replay-input, or matched-snap mismatches across all 12-trip
  and 26-trip runs at both budgets (including trips 1 and 11). Extended verification across all 60
  seed-52 trips matched the monolithic Python oracle on 59/59 routable trips and 1/1 unreachable
  trip (row 26) at both 32 MB and 192 MB, and 800/800 independent endpoints (including 2 no-road
  outcomes) matched exactly.
* **Storage and preparation tradeoff**: All 64/64 Atlanta tiles built exact affine transit cores.
  Offline sidecar size grew from 302.63 MB to 328.21 MB (+25.58 MB / +8.5%: 6.78 MB search cores
  plus 18.78 MB compact unpack chunks). One-time offline preparation grew from 33.37 s wall
  (23.17 CPU s, 113.6 MB peak) to 87.51 s wall (85.89 CPU s, 185.0 MB peak), streaming one tile
  at a time.
* **Bounded eviction**: At 32 MB on 26 trips, `peak_page_bytes` stayed at 22.06 MB within the
  22.07 MB page budget while actively evicting 47 decoded full pages and 25 transit chunks, cutting
  logical disk reads by 5.6x (505.35 → 89.94 MB) and p95 latency by 8.4x (252.7 → 30.0 ms).

### Ordered Atlanta results with spatial blocks

Fresh offline Windows release build, seed 52, 12 trips in distinct minutes, fine
bounds. Medians by column over three fresh processes per configuration; decimal MB.
This was a heavily contended shared host, not a capacity estimate. In particular,
192 MB indexed query times ranged from 4.95 to 11.49 s. Compare CPU and logical
reads as well as wall time. Peak is Windows peak working set, not retained payload.

| Budget / snap source | Load s | Loaded / peak MB | Snap s | Query wall / CPU s | Routes/h including snaps |
|---|---:|---:|---:|---:|---:|
| 32 MB / raw | 12.97 | 90.9 / 130.4 | 7.21 | 14.11 / 2.69 | 3,061 |
| 32 MB / blocks | 12.29 | 90.6 / 125.3 | 0.84 | 8.86 / 1.72 | 4,878 |
| 192 MB / raw | 10.07 | 90.9 / 180.6 | 6.26 | 12.11 / 2.58 | 3,566 |
| 192 MB / blocks | 10.79 | 90.9 / 171.7 | 0.60 | 5.41 / 1.52 | 7,989 |

All runs loaded ranks (1,024,044 bytes resident after 12 trips). No independent
endpoint, route, replay-input or matched-route mismatches, including trips 1 and 11.
Disabling ranks changed the winning pieces at endpoint positions 3 and 22. Snap I/O
excluding ranks fell from 447.97 / 410.92 MB of raw tiles to 2.83 MB of spatial
blocks and directories at either budget. Offline preparation grew from 78.92 to
302.63 MB and from 8.38 to 23.03 CPU seconds (one run each).

The independent 800-endpoint sample matched exactly in all four configurations,
including two no-road outcomes. At 32 MB, raw vs indexed wall time was 121.95 vs
9.70 s (43.63 vs 5.06 CPU s, 115.9 vs 109.1 MB peak). At 192 MB it was 198.47 vs
22.36 s (42.67 vs 6.03 CPU s, 117.6 vs 113.5 MB peak). One run per configuration;
the spatial LRU evicted 2,998 and 2,668 entries respectively without changing answers.

### Historical mixed-minute final-leg bounds and decoded page reuse

For finer cells run `prepare` with `--fine-bounds` into a new directory, then `native`
with that directory and `--cache-bytes 32000000` or `--cache-bytes 192000000`.
Windows, same 12 trips (seed 52, 08:15-08:26), three interleaved fresh processes per
configuration, medians by column. Before: original prepared mode. After: final-leg
bounds, decoded LRU and finer cells. Times in seconds; decimal MB. Concurrent load
varied substantially: compare within this experiment, not with historical wall times.

| MB / version | Load | Loaded / peak RSS | Snap | Non-snap wall / CPU | Rust sweep | Page reads / MB | Raw reads / MB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 32 before | 1.60 | 89.4 / 147.9 | 1.07 | 1.85 / 1.69 | 0.82 | 373 / 452.43 | 122 / 447.97 |
| 32 after | 3.08 | 90.6 / 129.2 | 1.51 | 1.55 / 0.91 | 0.83 | 104 / 126.57 | 122 / 447.97 |
| 192 before | 1.60 | 89.5 / 172.6 | 1.02 | 2.20 / 1.63 | 1.19 | 279 / 338.22 | 112 / 410.92 |
| 192 after | 4.11 | 90.7 / 179.3 | 1.19 | 0.99 / 0.77 | 0.52 | 44 / 53.56 | 112 / 410.92 |

* All 12 matched the oracle on identical snaps in every run; trips 1 and 11 differed
  with independent snaps as before. Query wall including snaps was 2.92 to 3.06 s
  at 32 MB and 3.22 to 2.09 s at 192 MB. No end-to-end win established at 32 MB.
* The final-leg bound alone on the old index reduced sweeps from 1,233 to 340 and
  expansions from 4,079,386 to 2,175,294. Finer cells reduced them to 249 and 1,806,130.
  The fine sidecar was 78.92 MB (1.93 MB bounds vs 0.77 MB); preparation took 18.27 s
  wall, 10.02 s CPU, 112.4 MB peak. The original sidecar was 77.76 MB.
* Both budgets built 116 weighted pages, down from 373 / 279. At 32 MB, 12 decoded
  hits and 91 evictions with a 22.02 MB combined page peak show that pruning works
  without fitting the package. At 192 MB, all 44 requested pages stayed cached (72 hits,
  no evictions, 68.57 MB combined peak). Reweighting still covers whole touched pages;
  median load / reweight / bounds times were 0.24 / 0.18 / 0.12 s and 0.13 / 0.14 / 0.10 s.

### Earlier prepared baseline

Paired Windows run (seed 52, 12 trips, 08:15–08:26, 32 MB budget, same concurrent
snapper revision and identical tile snap directions/fractions verified against the
oracle file). Each phase ran in a fresh process; shared machine load varied. Throughput
extrapolates **query wall time only**, not startup or preparation. Logical reads do
not account for the OS cache. MB are decimal; RSS is Windows working set.

| Phase | Startup s | Loaded / peak MB | Wall s | CPU s | Routes/h | Query reads / MB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Python monolith | 75.94 | 635.0 / 995.4 | 26.32 | 8.41 | 1,641 | resident |
| Native raw | 7.11 | 89.5 / 154.7 | 33.78 | 13.38 | 1,279 | 744 / 2,688.49 |
| Native prepared | 12.40 | 91.1 / 148.5 | 11.08 | 4.30 | 3,898 | 122 raw + 373 pages / 900.40 |

* Package build: 0.30 s graph load, 57.57 s build, 746.5 MB peak. Separate preparation:
  3.87 s startup, 17.01 s build (8.39 CPU), 100.3 MB peak; 64 raw tiles (229.55 MB)
  plus a second pass over compact pages. Output 77.76 MB, including 0.77 MB of bounds.
* Exclusive times: raw file loading 9.99 → 1.83 s, raw derivation 14.25 s replaced
  by 2.96 s page load/reweight, Rust sweeps 6.41 → 3.87 s. Inclusive snap time
  3.22 → 3.45 s; all non-snap work 30.56 → 7.64 s. p50/p95 2.73/4.57 → 0.92/1.80 s.
* Sweeps 2,657 → 1,233; distinct query/tile pairs 494 → 279; expansions 7,222,114 →
  4,079,386. Both modes matched all 12 directed paths, costs, distances and ETAs on
  identical snaps. Independent snaps still differed on trips 1 and 11 (no order sidecar).

### Historical baseline before snapper changes

One Windows run, seed 52, distinct departures starting at 08:15, one sequential process
per phase, affinity to two CPUs, BLAS threads limited to one. Decimal MB; Windows peak
working set, not a cgroup measurement. Startup excludes Python launch and common imports.

* Build: graph load 0.24 s, tile build 43.68 s, peak 742.7 MB. 64 files, 229.55 MB,
  1,010,903 directed edges, 1,838,541 turns. The builder still needs the whole graph.
* Monolithic oracle: load 22.73 s, loaded 635.0 MB, peak 995.3 MB through timed queries,
  11.39 s for 12 routes (3,793/h extrapolated).
* Native tiled: load 4.38 s, loaded 89.6 MB, peak 160.4 MB, 37.20 s for 12 routes
  (1,161/h extrapolated; p50 2.97 s, p95 5.39 s). 742 raw file reads / 2,680,966,592
  logical bytes, including snaps and ETA. 2,657 sweeps across 494 distinct query-tile
  pairs needed 506 compact page constructions. Peak retained compact payload 23.99 MB;
  raw peak before eviction 11.74 MB. OS page cache effects are not measured.
* All 12 matched the monolith on identical snaps. **10/12 matched end to end**; trip IDs
  1 and 11 differed when the two routers snapped independently. Three trips had a tile
  snap tie. The benchmark reports both mismatch lists and exits nonzero on a matched-snap
  discrepancy. This small run demonstrates reduced residency, not a throughput gate pass.
