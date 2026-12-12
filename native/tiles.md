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
  `SearchLimitError`, never a partial answer. `route.states` counts those labels.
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

### Optional spatial snap blocks

Use `prepare_pages(store, directory, fine_bounds=True, snap_index=True)` for repeated
coordinate queries. Preparation adds `snap.bin` in the same checked pass over source
tiles. It packs up to 128 edges by geographic proximity, with bounding boxes covering
the full lines, original geometry for projection, and full-precision densified
vertices. Each tile has a checked directory of block bounds, locations and SHA-256
digests. Directories and blocks are verified on demand and share a byte-bounded LRU
in place of the raw tile cache. An oversized block is used but not retained. Active
buffers and copies of geometries still in contention are query scratch. Older page
sets and explicit radius snapping continue to use raw tiles.

The index changes how vertices are fetched, not how a snap is selected. The cutoff
is global across tiles, with equal-distance vertices retained for tie handling.
Highway/link filtering comes **after** selecting the 64 nearest vertices, not before.
The same rank reader, 5 cm hysteresis, piece selection and fractional projections
serve both paths. The optional `snap-order.json` and rank files must still be written
from the original graph with `write_snap_order(graph, root)`; the rank LRU is a
separate 4 MB maximum. Without ranks, ties use deterministic edge-key order. The
existing radius limit and potential ambiguity at a tied 64th vertex still apply.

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
