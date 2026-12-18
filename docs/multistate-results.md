# Multi-state package: build, parity, G6/G7/G8 (work-plan step 8)

Step 8 of [national-tiles.md](national-tiles.md) (#56): the query kernel and a multi-state package, with gates
G6, G7 and G8 measured at that scale. Gate definitions are in section 12 of that document. Every number here was
**measured** unless it is labelled *extrapolation* or *estimate*. Failures and exclusions are counted in every
denominator.

**Host.** Windows 11 (10.0.26300) laptop: AMD Ryzen 5 7235HS (8 logical CPUs), 16.8 GB RAM, NVMe SSD (Micron
MTFDKCD512QGN). Two to three other agents shared the host throughout, so only about 2.5-5 GB of RAM was free.
Wall times are pessimistic, so read CPU times first. Memory figures are Windows working sets or Job Object commit.
None is a cgroup figure, so **no memory number here qualifies for a gate** (design 8.2, R9).

**Code.** The package was built at `cc382c1` (#110). All later measurements ran on `e23b1b9` (#109) plus this
PR's changes ("v3" below: lazy bounds, tile heap, vectorised snap ordering and the page-admission fix). The
earlier rows of the G7a table used intermediate states of the same branch, as labelled. Scripts:
`benchmarks/multistate.py` (all phases) and `benchmarks/procmon.py` (process-tree meter). The data and packages
are not in the repo; they are under `C:\Users\walte\opennav-data\`.

## 1. Input and build

Input: Overture `2026-11-18.0`, road rows whose bbox meets `-90.31,30.22,-75.46,36.68` (GA, AL, SC, TN, NC, plus
fringes of MS, FL, KY, VA, AR and MO). That is 8,576,119 rows in a 1.63 GB parquet with 60 row groups; it was
downloaded earlier and not again.

```
python -m benchmarks.procmon --out build.json --watch ms-pkg --watch ms-pkg.work --min-free-gb 12 -- \
  python -m opennav.tiles build-streaming multistate-2026-11-18.0/segments.parquet ms-pkg --tile-edges 15000 \
  --workers 4 --memory-mb 3000 --national \
  --anchor atlanta=-84.75,33.50,-84.20,34.05 --anchor birmingham=-87.10,33.25,-86.50,33.80 \
  --anchor charleston=-80.30,32.60,-79.70,33.10 --anchor charlotte=-81.15,34.95,-80.55,35.50 \
  --anchor nashville=-87.10,35.90,-86.45,36.45 --anchor raleigh=-78.95,35.55,-78.35,36.10 \
  --data-version multistate-2026-11-18.0
```

**Anchors** (design R4/P8). The list of up to 30 anchors already supported explicit boxes, so no code change was
needed. Atlanta's box is the existing region box. The other five are metro boxes of the same size (about 0.55°),
chosen by hand. Each anchor replays the Atlanta-calibrated model's *structure* (`urban` density, normaliser, core),
not a calibration of that metro. Traffic outside the anchors is free flow (factor 1.0). The departure clock is read
as given (Eastern offset), so Central-time anchors (Nashville, Birmingham) get Eastern clock minutes. That is a
known limitation, not a measured effect.

| Quantity | Measured |
|---|---|
| directed edges / nodes / turn arcs | **24,998,416** / 10,751,139 / 46,315,638 |
| tiles (15,000-edge target) | **1,667** (7,051-15,003 edges; median file 3.6 MB, largest 6.1 MB) |
| cross-tile (ghost) arcs / bans / x-edges | 635,347 / 44,231 / 161,320 |
| package | **6,186,786,400 bytes** (247 B/edge; Atlanta: 227) |
| wall time | **1,605 s** (map 1,200, nodes 92, route 20, edges and urban 99, index 42, tiles 141) |
| CPU observed (sum over processes) | 3,947 s |
| peak memory | sum of process working sets **2,111 MB** (budget 3,000). Main process 1,165 MB, workers <= 478 MB each |
| peak disk (spills + package) | **12.72 GB**; free disk never below 25.0 GB |
| anchor domains | atlanta 435,503 nodes, birmingham 174,042, charleston 148,834, charlotte 431,798, nashville 278,864, raleigh 342,761 |

Nothing broke at this scale in the builder. One thing to watch: the main process peaked at 1,165 MB of working
set, about twice the per-worker share of 600 MB, during the node/plan stage. The spill views it reads are mmapped,
and Windows counts touched mapped pages in the working set. Private memory for the build was not recorded, so it
is not known how much of that peak is reclaimable file pages. The national build will show whether this grows
with the input.

The Atlanta-only package for P8 was built the same way from the Atlanta region parquet (`--national --anchor
atlanta=...`, 2 workers, 800 MB): 1,010,903 edges in 68 tiles, 229,781,744 bytes, 173 s, 705 MB peak.

## 2. Query sidecar (overlay, transit cores, bounds)

The native router needs the prepared sidecar (native/tiles.md). At this scale the default lower-bound graph is
**skipped**, because 635,347 ghosts exceed its 250,000 limit. Without it, long trips sweep most of the package:
on 300 trips the mean was 160.7 CPU-ms/trip against 69.9 with bounds, and long trips touched 1,024 tiles against
116. This PR therefore adds:

- `bounds_cell_deg` and `bounds_limits` to set a coarser cell size and higher limits;
- `prepare_bounds` to rebuild only the bounds of an existing sidecar;
- `workers=N` to prepare tiles in N processes. The output is byte-identical to one process (tested, and
  re-checked on this package: the 0.02° bounds were rebuilt twice with identical bytes).

```
python -m benchmarks.procmon --out prepare.json --watch ms-pages -- python -m benchmarks.multistate prepare \
  ms-pkg ms-pages --workers 4 --bounds-cell 0.05 --max-tiles 100000 --max-ghosts 5000000 --max-groups 300000 --max-arcs 30000000
python -m benchmarks.multistate bounds ms-pkg ms-pages --bounds-cell 0.02 --workers 4 --max-tiles 100000 \
  --max-ghosts 5000000 --max-groups 1000000 --max-arcs 60000000
```

| Part | Bytes | Notes |
|---|---:|---|
| `snap.bin` (spatial snap blocks) | 7,100,704,208 | 75 % of the sidecar, 1.15x the package |
| `pages.bin` (search pages) | 1,908,723,392 | |
| `transit.bin` (exact affine transit cores) | 479,347,462 | core chunks 97.3 MB, unpack chunks 382.1 MB; all 1,667 tiles contracted |
| `bounds.bin` at 0.05° / 0.02° / 0.01° | 9,324,568 / 28,408,280 / 51,485,784 | 31,152 / 69,075 / 107,918 groups; 643,476 / 2,208,500 / 4,105,744 arcs |
| **sidecar total (0.02° bounds)** | **9,517,781,573** | 1.54x the package |

Preparation took 1,530 s wall with 4 workers (3,481 CPU-s observed), peaking at 840 MB of process-tree working
set and 196 MB private per process. Rebuilding the 0.02° bounds took 106.7 s with 4 workers (0.01°: 94.6 s).

## 3. Parity at scale

**Method.** The monolithic oracle (`Router`, Python) loads each clip: Atlanta from its region `graph.pkl`, and
Charlotte from `build_graph` of the multi-state parquet rows whose bbox meets the Charlotte anchor box (333,478
rows, 981,012 edges). The Atlanta clip of the multi-state parquet has exactly the region parquet's 357,000 row ids.

The trips are 300 per metro, drawn from package nodes inside each box shrunk by about 8 km, with departures
spread over the week: 210 local trips under 25 km and 90 regional trips of 25-150 km.

The **native router on the multi-state package** snaps first. The oracle then routes the same trips twice:
independently (its own snaps), and matched (replaying the native snaps by edge key and fraction). A route is
"identical" when the ordered edge-key hash is identical and cost, distance and ETA agree within 1e-9 relative or
1e-6 absolute. A path that differs is checked for edges outside the clip (a boundary effect).

| | Atlanta | Charlotte |
|---|---|---|
| trips / routed by native | 300 / 298 | 300 / 300 |
| failures | 1 unreachable (id 58), 1 no road within 2 km (id 264): **the oracle fails the same two** | 0 |
| matched snaps: identical routes | **298 / 298** | **300 / 300** |
| largest ETA difference (relative) | 2.9e-16 | 2.3e-16 |
| routes leaving the clip | 0 | 0 |
| independent snaps: endpoints same / fraction-only / other edges | 63 / 517 / 18 of 598 | 81 / 510 / 9 of 600 |

So search and ETA are exact at scale; boundary effects did not occur for these inner-box trips. The independent
snap differences come from the projection constant. The multi-state router projects at the package's global
median latitude (34.7466°); each monolith projects at its own (Atlanta 33.82°). That shifts snap fractions by up
to 0.025 and sometimes picks another edge: 18 and 9 endpoints, 26 and 21 of them flagged as snap ties.

This is design risk **R5**, still open. national@1 already records a per-tile `proj_lat0`, but the router does not
use it yet. A national snap must use a per-tile (or per-anchor) constant before its snaps can be compared with
regional oracles.

**P8 (Atlanta ETAs inside the multi-state package vs the Atlanta-only package):**

* Stored columns (`benchmarks.multistate columns`): all **1,010,903** Atlanta edges are present in the multi-state
  package. `urban`, `inbound`, `dist_core_km`, `length_m`, speed, class, flags, both bearings and `rev_key` are
  **bit-identical on every edge**. The only differences are 1,399 `dst_node_key` values at the clip boundary: a node
  key is its smallest car piece end, and rows outside Atlanta add pieces there. Those nodes also see more roads, so
  their node context and turn costs can differ, a boundary effect for routes through them.
* Routes: with identical snaps (`native --replay-snaps`), **298 / 298 identical paths and bit-identical ETAs** (the
  2 failures fail in both). With each package's own snaps, 296 of 298 trips get different fractions (R5 again).
  ETAs then differ by p50 5.9e-6, p99 6.1e-5, and up to 11.6 % on the 2 routes whose snapped edges differ.

**P8 passes.** The anchored traffic columns and the routes do not depend on the rest of the package.

## 4. G7a: speed on the multi-state package

**Trips.** 2,400 trips drawn from 60,000 package nodes, weighted by tile edge counts (seed 52):

| Class | Trips | Great-circle distance |
|---|---:|---|
| local (< 25 km) | 840 | median 16 km |
| regional (25-150 km) | 840 | median 101 km |
| long (>= 150 km) | 720 | median 482 km, max 1,229 km (multi-state) |

Departures are random minutes of one week. Each run is one process routing all trips in file order with a
200 MB page budget (`--cache-bytes 200000000`). CPU is `process_time` per trip, which has 15.6 ms resolution on
Windows, so means are reliable and single values are not. The denominator always includes the 5 unreachable
trips (`no_route`).

| Kernel and bounds | Mean CPU ms/trip | p50 / p99 CPU | p50 / p99 latency ms | Notes |
|---|---:|---:|---:|---|
| no bounds graph (default limits), v3, first 300 trips | 160.7 | | 68 / 724 | long trips touch 1,024 tiles |
| #110 kernel, 0.05° bounds | 115.8 | 78 / 500 | 131 / 1,179 | needs this PR's limits to have bounds at all |
| + lazy bound settling (Rust) | 101.7 | 63 / 516 | 70 / 928 | exact: same routes |
| + 0.02° bounds | 82.1 | 63 / 281 | 68 / 300 | |
| 0.01° bounds instead | 93.9 | 63 / 250 | 72 / 286 | a bigger bound graph costs more than it prunes |
| **v3 (+ tile heap, vectorised snap ordering), 0.02°** | **71.1** | 47 / 266 | **51 / 288** | final |

By class (v3): local **28.9** ms CPU (p99 latency 101 ms, 6.8 tiles), regional **55.7** (126 ms, 22.9 tiles),
long **138.3** (327 ms, 117 tiles). All variants produced **identical routes** on all 2,395 routable trips (checked
against the first run).

For the final kernel, the profile phases add up as follows. Snapping is about 5 CPU-ms per point (10 per trip).
A long trip spends about 48 ms in core sweeps, about 30 ms settling the bound graph, and about 26 ms unpacking.

| G7a clause | Gate | Measured | Result |
|---|---|---|---|
| mean CPU per trip (2,400 trips, failures included) | <= 50 ms | **71.1 ms** (61 excluding the ~10 ms of snapping) | **FAIL** (passes narrowly after section 10: 46.4-49.2 ms) |
| p99 latency | <= 500 ms | **288 ms** | pass |
| cold start (process start to router ready) | <= 30 s | **2.5 s**; first query 22 ms | pass |
| time-key quantisation, ETA deviation at p99 | <= 0.5 % | **0 by construction**: the kernel serves every minute exactly (exact affine transit cores) | pass (no quantisation) |

On the cold start: the OS cache was probably warm for the small startup files, which are the 0.6 MB index, the
28 MB bounds file and the manifest. Reading them uncold at the measured rate adds well under 1 s.

**Quantisation, measured anyway** (design F2): the same 2,400 trips routed at the nearest of 5 keys per day
(03:00, 08:00, 12:00, 17:30, 21:00). Against the exact minute, the ETA deviation was p50 0, p95 0.97 %, **p99
3.27 %** and max 8.7 % over 2,392 trips. The 3 zero-length trips were excluded. Trips with an endpoint in an anchor
reach p99 **5.35 %**, and 38 paths changed. **F2 (fewer stored keys) would fail G7a.** The exact-minute kernel is
the only one tried here that passes this clause.

**Fallback ladder.** Only cheap F1-type knobs were applied: the bound cell size, tuned as above. F1 proper (a
different tile size) needs a full rebuild: 52 minutes, plus 16 GB of disk this host could not spare alongside the
current package. It was not tried, and it is the next lever. F2 is ruled out above. F3/F4 change semantics and
were not used: that is the owner's decision. Without them, closing the gap to 50 ms needs one of these:

- the design's level-2 skeleton (cells over tiles), so that long trips sweep far fewer, larger units;
- moving the Python per-sweep and unpack loops into Rust (about 60 ms of a long trip's 138 is Python glue);
- cheaper snapping.

## 5. G7b: overlay bytes and build hours

Measured at 24,998,416 edges, then *extrapolated linearly* to the Lower-48 estimate of about 158 M directed edges
(x 6.32). The extrapolation assumes per-edge costs stay constant. It is not a measurement and does not cover a
different tile size, bound cell or host.

| Item | Measured (25.0 M edges) | *Extrapolation (158 M)* |
|---|---:|---:|
| tile package | 6.19 GB | ~39 GB |
| sidecar total (0.02° bounds) | 9.52 GB | ~60 GB |
| of which transit cores + bounds (the "overlay" proper) | 0.51 GB | ~3.2 GB |
| of which snap blocks | 7.10 GB | ~45 GB |
| bound graph (0.02°) | 69,075 groups, 2.2 M arcs, 28 MB | ~440 k groups, ~14 M arcs, ~180 MB |
| package build | 1,605 s wall, 4 workers (3,947 CPU-s) | ~6.9 CPU-h; *estimate* 30-45 min on 16 workers |
| sidecar preparation | 1,530 s wall, 4 workers (3,481 CPU-s) + 107 s bounds | ~6.1 CPU-h; *estimate* 25-40 min on 16 workers |
| peak disk | 12.7 GB (build); package + sidecar 15.7 GB | build ~80 GB; package + sidecar + input ~105 GB |

The bound graph is per worker and today exists in three copies (encoded bytes, a SciPy CSR for the older v1 path,
and the Rust copy). The ledger charged 57 MB per worker at 28 MB on disk. At about 180 MB nationally that would
take about 1 GB for 2 workers. The national run must therefore use a coarser cell, for example 0.05° (about
59 MB, *extrapolated*), or share one copy. This was not measured.

## 6. G8: I/O

Logical bytes read per trip (v3, 200 MB budget, 2,400 trips): mean **6.24 MB**, p50 4.2 MB, p99 26.8 MB. Of
the mean, pages are 2.28 MB (the two endpoint tiles), transit chunks 3.69 MB and snap blocks 0.27 MB, in 40.7
reads of 153 KB on average. These are logical reads, an upper bound on disk reads: OS cache hits are included,
because Python's buffered file reads are counted.

Sustained, one worker read 82.5 MB/s.

Disk random-read rate (`benchmarks.multistate diskread`, Windows `FILE_FLAG_NO_BUFFERING`, one outstanding read,
2,000 reads at random aligned offsets of the 7.1 GB `snap.bin`):

| Block | 64 KiB | 128 KiB | 160 KiB | 256 KiB | 1 MiB |
|---|---:|---:|---:|---:|---:|
| MB/s | 186 | 335 | 374 | 538 | 1,403 |

Applying G8 at the observed mean read size (153 KB, so the 160 KiB rate):

- **Allowed:** 0.5 x 374 = **187 MB/s**.
- **Needed:** 100,000 trips x 6.24 MB in 3,600 s = **173 MB/s**, or 2 workers x 82.5 = 165 MB/s.

**G8 passes on this NVMe, narrowly (about 7 % headroom).** It is *extrapolated* from multi-state trips, whose
long-trip share and tile size set the bytes per trip. A national mix with longer trips, or a slower disk on the
benchmark host, fails it. The disk class must be reported with step 9.

## 7. G6 proxy: two workers (`opennav tiles measure`, #109)

The step-5 meter merged, so it was used. These are Windows Job Object proxies, **not qualifying**. Both runs used
the first 600 G7a trips (599 routed, 1 snap error, counted), 2 workers, chunk 50, a 1 GB limit and the default
2-CPU affinity. The runs predate #113, which merged afterwards and changes how page cache and native scratch are
charged; they were not repeated with it.

| Per-worker cache | Peak job commit | After warm-up | Ledger vs meter: peak / after warm-up | Ledger lines at peak (both workers) |
|---|---:|---:|---:|---|
| 200 MB | **764 MB** | 726 MB | -13.7 % / -9.4 % | runtime 201, pages 306, overlay 114, snap 37 MB |
| 100 MB | **554 MB** | 519 MB | **-16.9 %** (outside 15 %) / -11.8 % | runtime 202, pages 106, overlay 114, snap 37 MB |

No limit hits, OOM kills or abnormal exits occurred, and every trip was accounted for. The Atlanta G6 target
(350 MB for 64 tiles) is not the target at this scale, and the 100 MB run exceeds it, as the tool reports. The
design's national total of 1 GB includes page cache, which a Job Object does not charge. So these figures say:
two workers fit in 0.55-0.76 GB of private memory, plus page cache that was not measured. The large lines are the
Windows interpreter at about 100 MB per process and the overlay copies (section 5).

## 8. What this PR changed, and why

1. **Bounds at scale** (`native_pages.py`): `bounds_cell_deg`, `bounds_limits`, `prepare_bounds`, and stats that
   say why bounds were skipped. Without this, the default limits silently dropped the bound graph at 635,347 ghosts.
2. **Parallel preparation** (`prepare_pages(..., workers=N)`, `prepare_bounds(..., workers=N)`): pages, snap blocks,
   bound groups and arcs, and transit cores per tile in spawned processes, written in tile order. The output is
   byte-identical (tested). The snap block writer was split into encode and write steps (`snap_pages.py`).
3. **Page admission bug** (`native.py`): once the transit LRU filled the page budget, admitting a page's weights
   evicted the decoded page itself. Every later lookup in the same query then re-read it: up to 114 x 1.1 MB per
   query here. Regression test added; it fails without the fix.
4. **Lazy bounds** (`transit.rs`): the bound graph's reverse Dijkstra settles groups on demand, and stops at the
   best known route. Before, it solved the whole package graph per query. Routes are identical.
5. **Tile heap** (`transit.rs`): picking the next tile scanned every tile per sweep (O(tiles x sweeps)). A lazily
   deleted heap replaces the scan. Routes are identical.
6. **Snap ordering** (`snap.py`, `router.py`): the per-snap Python pass over every tile extent was vectorised.
   This cut snap CPU from about 10 to about 5 ms per point here; at national tile counts the old pass would cost
   tens of ms per snap.

## 9. What the national run (step 9) needs

**Superseded for the sidecar, the allocator and the measured run by section 19** ("Recommended national commands").
The package flags below still apply.

The target host is a 16-core Windows machine with 33 GB RAM and 140 GB disk. These are *estimates* from section 5.

```powershell
$env:PATH = "$HOME\.cargo\bin;$env:PATH"
cargo build --offline --release --lib --manifest-path native/Cargo.toml --target-dir D:\opennav\native-target
$env:OPENNAV_TILE_LIBRARY = 'D:\opennav\native-target\release\opennav_shortcuts.dll'
# 1. package (~30-45 min, peak disk ~80 GB plus the input, memory per --memory-mb; leave >= 8 GB free RAM)
python -m benchmarks.procmon --out us-build.json --watch D:\opennav\us-pkg --watch D:\opennav\us-pkg.work --min-free-gb 15 -- `
  python -m opennav.tiles build-streaming D:\opennav\us-segments D:\opennav\us-pkg --tile-edges 15000 `
  --workers 14 --memory-mb 20000 --national --anchor ... --data-version us-2026-11-18.0
# 2. sidecar (~25-40 min, ~60 GB, ~200 MB per worker); coarse bounds to keep the per-worker copy small
python -m benchmarks.procmon --out us-prepare.json --watch D:\opennav\us-pages --min-free-gb 15 -- `
  python -m benchmarks.multistate prepare D:\opennav\us-pkg D:\opennav\us-pages --workers 14 --bounds-cell 0.05 `
  --max-tiles 100000 --max-ghosts 10000000 --max-groups 2000000 --max-arcs 100000000
# 2b. landmarks into us-pages, then the compact v2 sidecar (section 11; section 15: --workers N gives the same
#     bytes in parallel). Or skip the v1 sidecar: `prepare ... --compact` writes us-pages-v2 directly (section 15)
python -m benchmarks.procmon --out us-compact.json --watch D:\opennav\us-pages-v2 --min-free-gb 15 -- `
  python -m benchmarks.multistate compact D:\opennav\us-pkg D:\opennav\us-pages D:\opennav\us-pages-v2 --landmarks 8 `
  --workers 14
# 2c. tighter bounds on the v2 sidecar, in place (section 16: highway groups + traffic deltas, from the transit
#     cores; ~185-210 MB per copy and ~2-5 min with 14 workers, both *estimated*)
python -m benchmarks.procmon --out us-bounds.json --watch D:\opennav\us-pages-v2 --min-free-gb 15 -- `
  python -m benchmarks.multistate bounds D:\opennav\us-pkg D:\opennav\us-pages-v2 --bounds-cell 0.02 `
  --major-cell 0.001 --workers 14 --max-tiles 100000 --max-ghosts 10000000 --max-groups 2000000 --max-arcs 100000000
# 3. trips, G7a/G8 on one process, then the 2-worker batch under the meter (all on the v2 sidecar)
python -m benchmarks.multistate trips D:\opennav\us-pkg us-trips.csv --n 100000 --pool 400000 --seed 52
python -m benchmarks.multistate native D:\opennav\us-pkg D:\opennav\us-pages-v2 us-trips.csv us-g7a.json --limit 5000
python -m benchmarks.multistate diskread D:\opennav\us-pages-v2\details.bin --block 40960 --n 2000 --seed 52
python -m opennav.measure --engine native-tiles --package D:\opennav\us-pkg --pages D:\opennav\us-pages-v2 `
  --trips us-trips.csv --workers 2 --chunk 500 --cache-bytes 150000000 --memory-max 1000000000 `
  --disk-label "NVMe, local" --report us-g9.json
```

- **Disk:** the input is about 5-7 GB, the package about 39 GB and the sidecar about 60 GB, so about 105 GB
  persist. The v2 sidecar (section 11) adds about 12 GB (*estimate*). After step 2b, v1's `pages.bin` and
  `transit.bin` may be deleted if no bounds rebuild is planned. The build adds about 41 GB of spills on top of the package, which are deleted before preparation
  starts. That fits in 140 GB with about 30 GB spare, but leaves no room for a second sidecar variant: rebuild
  bounds in place with `bounds` instead.
- **Time for #52:** at the measured 71 CPU-ms/trip, 100,000 trips take 7,100 CPU-s, which is 3,550 s on 2 workers
  with no slack against the 3,600 s limit. Long national trips cost more, so **G9 is expected to fail on time
  unless the kernel gets faster** (section 4). After section 10 the multi-state mean is about 48 ms, but the
  *estimated* national mean is still 75-110 ms (3,750-5,500 s on 2 vCPUs): G9 is still expected to fail on time.
  After section 11 (landmarks, compact sidecar) the *estimate* is 47-68 ms (2,350-3,400 s): expected to pass.
- **Memory:** G9 needs a Linux cgroup host (R9). Windows runs are proxies only.
- **Anchors:** the national anchor list (metro boxes or CBSA) is still open (R4). Traffic outside the anchors is
  free flow.

## 10. G7a mean CPU: follow-up (#56)

The same package, sidecar, 2,400 trips and 200 MB page budget as section 4, with the kernel changes listed
below. **Routes are unchanged:** every run below was compared with the v3 reference run
(`benchmarks.multistate compare`). On all 2,395 routable trips the path, cost, distance and duration were
identical (`path_diff 0`, `numeric_diff 0`, ETA deviation max 0), and the same 5 trips were `no_route`. A
harness compared path hash, cost, distance, duration and status bit for bit on the first 300-600 trips after
every change, and also on 300 trips with the Python unpacking fallback forced.

The sidecar's `index.json` was given #115's shortcut validity key, which this reader requires. Nothing else was
rebuilt. The old index already bound the same package manifest and parameters, and `engine/profile.py` has not
changed since. The bytes read per trip are unchanged (6,244,277.65).

**Host load.** The host was shared with other agents (a tile-gates run, a Rust/Lean build, a browser,
Defender). It was not idle at any point. The system-wide CPU load during each run is listed; it includes this
benchmark's own share (about 12.5 %). CPU is `process_time` per trip; latency is wall time.

| Run (this PR's final code) | Host busy | Mean CPU ms/trip | p50 / p99 CPU | p50 / p99 latency ms | Cold start | First query |
|---|---:|---:|---:|---:|---:|---:|
| 1 | 85 % | **49.2** | 31 / 203 | 40 / 224 | 2.82 s | 22 ms |
| 2 | 84 % | **46.4** | 31 / 188 | 34 / 209 | 2.73 s | 20 ms |
| 3 | 82 % | **47.2** | 31 / 188 | 34 / 207 | 2.50 s | 24 ms |

An earlier set of three runs, before change 5 below, ran on a 94-99 % busy host. It gave 48.6, 50.1 and
50.8 ms (p99 latency 418, 245 and 399 ms; cold start 5.5, 4.8 and 2.9 s). Those runs show how much contention
alone moves the numbers: the final change saves under 1 ms (see the profile).

By class, mean CPU ms/trip over the three final runs: local **23.3**, regional **34.2**, long **91.7**. In
section 4 (v3) these were 28.9, 55.7 and 138.3.

| G7a clause | Gate | Before (v3, section 4) | After (3 runs) | Result |
|---|---|---:|---:|---|
| mean CPU per trip (2,400 trips, failures included) | <= 50 ms | 71.1 ms | **49.2 / 46.4 / 47.2 ms** | **pass, narrowly** (0.8-3.6 ms margin, busy host) |
| p99 latency | <= 500 ms | 288 ms | **224 / 209 / 207 ms** | pass |
| cold start (process start to router ready) | <= 30 s | 2.5 s | **2.8 / 2.7 / 2.5 s** | pass |
| time-key quantisation, ETA deviation at p99 | <= 0.5 % | 0 | **0** (identical ETAs to v3, which serves every minute exactly) | pass |

**Profile after** (2,400 trips, thread CPU time per phase, exclusive of nested phases; 49.9 ms/trip including
about 1-2 ms of profiling overhead):

| Phase | CPU ms/trip | Before (v3, wall ms/trip, busier host) |
|---|---:|---:|
| snapping, 2 points | 8.8 | 10.6 |
| Rust search: core sweeps (`run_cores`, `step_core`) | 8.6 | 21.4 |
| Rust search: bound settling before the first tile pick (`report`) and start tile (`add_start`) | 8.9 | 15.7 |
| Rust search: goal tile, reweighting, setup | 4.0 | 2.1 + reweighting |
| chunk I/O: read, layout, admission and LRU | 11.2 | about 8 + 3.5 decode |
| SHA-256 of every chunk read | 4.0 | 5.7 |
| path unpacking | 3.0 | 6.6 |
| other Python glue | 1.6 | |

Bound graph work, from the kernel's counters: groups settled per trip fell from 30.8k to 13.3k on average. Local
trips settle 294 groups (5.9k before), regional 4.3k (27k before) and long 39-42k (63k before).

### What changed (all exact: the tile pop order and every label are unchanged)

1. **Lazy bound keys** (`transit.rs`). Before a route is known, an arrival takes a provisional bound: the floor
   of the bound heap, which is a valid lower bound. `next()` makes a tile's key exact (settling the bound graph
   only as far as that key) before the tile can be chosen, then puts it back. So a tile is never chosen on a
   provisional key. Once a route is known, groups are settled only until each prune decision is decided. The
   exit bound of a start tile or core sweep is computed only once a route is known. All keys pending on one
   tile are resolved in one pass.
2. **Indexed 4-ary heap** with decrease-key (`heap.rs`) for the bound graph and the endpoint-tile Dijkstras.
   It pops in the same (cost, id) order as the old lazily deleted binary heap (tested against it).
3. **Batched core sweeps.** `opennav_tiles_v2_run_cores_v1` sweeps consecutive tiles whose cores are resident
   (a `core_table` of addresses kept in step with the LRU) without returning to Python. LRU recency is updated
   exactly as one `load_core` hit per sweep.
4. **Native run unpacking.** `opennav_tiles_unpack_run_v1` unpacks a run of consecutive shortcut steps in one
   tile in one call, with the same per-edge time formula (`clip(1 + u (alpha + krad beta), 0.8, 4) x free`).
   Same-tile full-page steps are vectorised per run.
5. **Chunk decoding.** Transit chunks hand column addresses to Rust straight from the checked header layout
   (`tile_layout`), without building numpy arrays. Arrays are built only for the Python fallback. Checks are
   unchanged: SHA-256 of every read, the header's bounds, dtype, shape and alignment. `decode_tile` caches
   dtypes and skips reshaping 1-D columns.
6. **Core LRU fast path** in `_QueryCache.load_core`.

### G8 after this change

The bytes per trip are unchanged, so the bytes reading of G8 is unchanged. The sustained reading is not.

- **Disk rate, re-measured:** at 160 KiB on `snap.bin`, three runs of 2,000 reads (seeds 52-54) gave 407, 424
  and 417 MB/s. Section 6 measured 374.
- **Bytes reading** (100,000 trips x 6.24 MB in 3,600 s): needs **173 MB/s**. That is 0.5 x disk rate allowed
  187 MB/s (section 6 disk rate) or 204 MB/s (today's lowest). **Pass, narrowly.**
- **Sustained reading:** one unthrottled worker now reads 105-122 logical MB/s (82.5 in section 6), because it
  routes faster. So 2 workers flat out would read **210-244 MB/s**, which is **above** 0.5 x disk rate.
  - These are logical reads, an upper bound on disk reads: OS cache hits are included.
  - Two workers at this speed would also finish 100,000 trips in about 40 minutes, not an hour.
  - Whether G8's "sustained MB/s" means the rate at the G9 deadline or the rate of unthrottled workers is the
    owner's call. Under the second reading G8 fails here. **Decided (#123): the rate at the required throughput**
    (100,000 trips / 3,600 s). The unthrottled rate is context only, so G8 is the bytes reading above.
- The lever for either reading is fewer bytes per trip. Unpack chunks are most of the transit bytes; a
  sub-chunked unpack format would read only the roots a path uses. That needs a sidecar re-preparation. Not
  done here.

### National projection (*estimate*, not measured)

These numbers use the measured fit below and an assumed national trip mix. The `trips` generator's default mix
is 35 % local, 35 % regional and 30 % long, with long trips up to 5,000 km.

- **Measured fit:** long-trip CPU on this set is **19.8 + 0.141 ms per great-circle km**, fitted on trips of
  150-1,229 km, means of three runs. By band: 228 km 51 ms, 444 km 83 ms, 734 km 124 ms, 1,028 km 163 ms.
  - The bound graph's settled region grows like a disk of radius about the trip length. That is inherent while
    keys stay exact and the pop order is unchanged.
- **National long trips:** random road-weighted pairs over the lower 48 are typically 1,000-1,500 km (*estimate*).
  At about 1,300 km a long trip costs about 200 ms. Allowing for superlinear growth beyond the fitted range,
  call it 180-300 ms.
- **National mean:** 0.35 x 23.3 + 0.35 x 34.2 + 0.30 x (180-300) is about **75-110 CPU-ms/trip**.
- **100,000 trips on 2 vCPUs:** 7,500-11,000 CPU-s, so **3,750-5,500 s**, against G9's 3,600 s. **G9 is
  expected to fail on time** without a further structural change. Candidates are the design's level-2
  skeleton, or goal-directed bound queries so that the settled region stops growing with the disk.
- **G8 nationally:** long trips read about 11.6 MB here at a 510 km mean. At national lengths that would be
  roughly 25-30 MB, so a national mean of roughly 11 MB/trip and about 300 MB/s needed. That **fails G8** on
  this disk unless bytes per trip fall. This is the same lever as above.

## 11. Long trips and bytes per trip: landmarks and a compact sidecar (#56)

Long-trip CPU grew about linearly with trip length (section 10: 19.8 + 0.141 ms/km), and bytes per trip grew
too (6.24 MB mean, 11.6 MB on long trips). Both are national blockers (G9 time, G8). This PR adds two exact
changes. [native/tiles.md](../native/tiles.md) describes them in detail.

1. **Goal-directed bound settling (ALT, `landmarks.bin`).** The lower-bound graph is settled in `dist + pot`
   order, with 8 landmarks, instead of plain Dijkstra order. So it settles a corridor, not a disk around the
   goal. Settled distances are still exact, and each tile is still chosen only on an exact key. So the tile
   order, every prune and every route are unchanged. A sweep's exit bound no longer settles extra groups.
2. **Compact sidecar (format v2).** It holds the same values bit for bit, in smaller checked pieces:
   - narrowed page columns;
   - pages without traffic drop their traffic columns;
   - edge keys and lengths move to checked 1,024-edge blocks (`details.bin`);
   - cores without traffic drop their affine columns;
   - unpack data is flattened per core arc into checked blocks of about 8 KB, so a path reads only the blocks
     of the arcs it uses. One native call expands all of a path's blocks.

**Exactness.** On all 2,400 trips, each of the three new runs was compared with the base run of the same pair
(`benchmarks.multistate compare`). Results: 2,395 identical, `path_diff 0`, `numeric_diff 0`, ETA deviation
max 0. The same 5 trips were `no_route`. `tests/test_native_compact.py` checks v2 + landmarks against v1
without landmarks bit for bit, at three page budgets. The label count (`states`) is the one field that may
differ (see native/tiles.md).

### Package and sidecar (rebuilt)

**Package.** It was rebuilt at `2fa4c39` (graph build 2, #116; the same tree as `8d19bb5`), because the old
`ms-pkg` predated graph build 2. Inputs: the six anchors of section 1 (Atlanta, Birmingham, Charleston,
Charlotte, Nashville, Raleigh), `--tile-edges 15000 --workers 4 --memory-mb 3000 --national --data-version
multistate-2026-11-18.0`.
- 1,667 tiles, 24,998,416 edges, 635,347 ghost arcs, 6,186,786,400 bytes.
- 1,026 s wall, 2,135 MB peak process-tree RSS, minimum free disk 12.9 GB.
- `verify`: OK, 1,667 tiles in 29.7 s.

The old `ms-pkg` and its sidecar were deleted. There is **no snap-order sidecar**: `write_snap_order` needs the
monolithic graph, which `build-streaming` never has (25 M edges). So snap ties are flagged
(`TileSnap.tie`), as before.

**v1 sidecar** (`prepare --workers 4 --bounds-cell 0.02 --max-tiles 100000 --max-ghosts 5000000 --max-groups
1000000 --max-arcs 60000000`, then 8 landmarks):
- 2,376 s wall, 752 MB peak;
- `pages.bin` 1,908,723,392; `snap.bin` 7,100,704,208; `transit.bin` 479,347,462; `bounds.bin` 28,408,280;
  `landmarks.bin` 4,421,184.

**v2** (`python -m benchmarks.multistate compact ms2-pkg ms2-pages ms2-pages-v2 --landmarks 8`):
- 364 s wall, 217 MB peak, one process.
- New files: `pages.bin` 729,034,721; `details.bin` 399,974,656; `transit.bin` 761,100,876 (1.89 GB in all).
  `snap.bin`, `bounds.bin` and `landmarks.bin` are hard links to v1. 1,297 of 1,667 tiles have no traffic.
- The v2 `transit.bin` is *larger* than v1's: flattened unpack blocks store each transit edge. A query reads
  far less of it.

### G7a: three interleaved pairs

**Method.**
- Frozen copies of the code and DLL, so no edit could reach a run.
  - Base: default branch `da43410` with the v1 sidecar.
  - New: this PR with v2.
- Runs alternate base, new, base, new, ...
- Both sidecars use v1 snap blocks (the Python `SnapPages` reader). #124's native snapping (snap.bin v2)
  landed later and is in neither column. The rebased branch, with the same DLL source plus #119-#124, was
  re-checked on the first 600 trips against new-3: 599 / 599 routable trips identical.
- 2,400 trips, 200 MB page budget, one process each.
- The host was shared (another agent's tile gates, a game, Defender). The load column is system-wide CPU,
  including this run's own share. It fell during the series, so **compare within a pair**. Pair 3 had the
  most similar load.

| Run | Host busy | Mean CPU ms/trip | Local / regional / long ms | p99 latency ms | Cold start | Bytes/trip | Reads/trip |
|---|---:|---:|---:|---:|---:|---:|---:|
| base-1 | 98 % | 55.1 | 28.3 / 39.8 / 104.4 | 344 | 4.9 s | 6,244,013 | 40.7 |
| **new-1** | 96 % | **41.4** | 26.4 / 33.9 / 67.7 | 199 | 4.8 s | **1,707,671** | 42.4 |
| base-2 | 98 % | 52.0 | 25.7 / 37.7 / 99.4 | 376 | 3.3 s | 6,244,013 | 40.7 |
| **new-2** | 88 % | **30.0** | 19.2 / 24.2 / 49.6 | 172 | 6.0 s | 1,707,671 | 42.4 |
| base-3 | 85 % | 36.9 | 18.4 / 26.6 / 70.5 | 184 | 2.5 s | 6,244,013 | 40.7 |
| **new-3** | 87 % | **29.3** | 18.1 / 23.3 / 49.6 | 171 | 2.5 s | 1,707,671 | 42.4 |

Means over the three runs of each:

| | Base | New | Ratio |
|---|---:|---:|---:|
| mean CPU ms/trip | 48.0 | 33.6 | 1.43x |
| local / regional ms | 24.1 / 34.7 | 21.2 / 27.1 | 1.14x / 1.28x |
| **long ms** (720 trips, mean 510 km) | 91.4 | 55.6 | **1.64x** (pair 3: 70.5 → 49.6, 1.42x) |
| long fit, ms | 20.4 + 0.139 / km | 16.3 + 0.077 / km | slope 1.8x (pair 3: 0.110 → 0.069, 1.6x) |
| long 900-1,300 km (45 trips) | 161.1 ms | 94.8 ms | 1.70x |
| **bytes/trip** | 6.24 MB | 1.71 MB | **3.66x** |
| long-trip bytes | 11.56 MB (3.15 + 0.0165 MB/km) | 1.91 MB (1.74 + 0.0003 MB/km) | 6.1x |
| mean read | 153 KB | 40 KB | |

**Targets.**
- Bytes/trip at least 2x lower: **met** (3.66x, and long-trip bytes now almost flat with length).
- Long-trip CPU at least 2x lower: **not met**. It is 1.64x on 3-run means and 1.42x in the closest-loaded
  pair; the slope per km is 1.6-1.8x lower.
  - **What is left** (profile of 179 long trips, thread CPU, busy host, 97 ms/trip in all):
    - core sweeps (`run_cores`) about 32 ms. This is about the same as before: the swept tiles (117 per long
      trip) are unchanged by construction.
    - snapping 12 ms;
    - endpoint tiles (`add_start` + `add_goal`) 12 ms;
    - unpacking 14 ms.
  - The bound search fell from 40.5k to 11.2k settled groups and from 1.25 M to 0.31 M arcs per long trip.
  - Halving long trips again needs fewer swept tiles, which is not exact under today's pop order (the
    level-2 skeleton of the design).
- G7a mean at most 50 ms with margin, aiming for 35 or less: **met**. 41.4 / 30.0 / 29.3 ms. The 41.4 run had
  a 96 % busy host.

| G7a clause | Gate | Base (3 runs) | New (3 runs) | Result |
|---|---|---|---|---|
| mean CPU per trip | <= 50 ms | 55.1 / 52.0 / 36.9 | **41.4 / 30.0 / 29.3** | pass |
| p99 latency | <= 500 ms | 344 / 376 / 184 | **199 / 172 / 171** | pass |
| cold start | <= 30 s | 4.9 / 3.3 / 2.5 s | **4.8 / 6.0 / 2.5 s** | pass |
| ETA deviation at p99 from time-key quantisation | <= 0.5 % | 0 | **0** (identical ETAs) | pass |

The base runs fail the mean clause on this busier host (55.1 and 52.0 ms); section 10 measured 46-49 ms at
82-85 % load.

### G8

- **Bytes reading:** 100,000 trips x 1.71 MB in 3,600 s needs **47.4 MB/s** (before: 173 MB/s).
- **Disk rate at the new mean read size** (40 KB): `diskread --block 40960 --n 2000`, seeds 52-54.
  - `snap.bin`: 37.5, 102.6 and 117.7 MB/s. `details.bin`: 118.7, 134.6 and 143.1 MB/s.
  - The disk was busy with other processes: 9-67 MB/s of background I/O was sampled right after. The 160 KiB
    rate measured 74-174 MB/s in the same window, against 407-424 in section 10.
  - Other block sizes on `snap.bin`, three runs each, MB/s:
    - 16 KiB: 61 / 56 / 49;
    - 32 KiB: 94 / 94 / 107;
    - 64 KiB: 186 / 72 / 79.
- **Result:**
  - 0.5 x the median 40 KB reading (102.6, `snap.bin`) allows 51.3 MB/s: **pass, narrowly**.
  - 0.5 x the `details.bin` readings allows 59-72 MB/s: pass.
  - 0.5 x the slowest reading (37.5 MB/s, taken during the background I/O) allows 18.8 MB/s: **fail**.
  - Under the same contended disk, the old format would need 173 MB/s against 37-87 allowed (0.5 x 74-174 at
    160 KiB): a clear fail.
  - Small reads are latency-bound at one outstanding read (about 0.25 ms each). G8 in MB/s at a 40 KB read is
    therefore a harsh reading. The need in reads is 100,000 x 42.4 / 3,600 = 1,180 reads/s, against about
    2,900-3,500 measured at QD1.
- **Sustained:** one unthrottled worker reads 31-42 logical MB/s (base: 73-145). So 2 workers read 63-84 MB/s,
  around 0.5 x the disk rate. Two such workers would finish 100,000 trips in about 35 minutes.

### Parity at scale (Atlanta, Charlotte) and P8, on the rebuilt package with v2

Method as in section 3: native on `ms2-pkg` + v2 with `--keep-keys`, then `oracle --parquet` on each clip
(graph build 2 from the clip parquet), then `compare`.

| | Atlanta | Charlotte |
|---|---|---|
| trips / routed by native | 300 / 298 | 300 / 300 |
| failures | 1 `no_route` (id 58), 1 no road within 2 km (id 264): **the oracle fails the same two** | 0 (the oracle routes all 300 too) |
| matched snaps: identical routes | **298 / 298** (ETA deviation max 0) | **300 / 300** (299 with ETA deviation 0, one at 2.4e-16) |
| routes leaving the clip | 0 | 0 |
| independent snaps: endpoints same / fraction-only / other edges | 582 / 0 / 16 of 598 (all 16 flagged ties) | 590 / 0 / 10 of 600 (all 10 flagged ties) |

Per-area projection (R5, #116) removed the fraction-only differences of section 3 (517 and 510 there). What
remains are snap ties, which a snap-order sidecar would settle; see above for why there is none.

**P8** (Atlanta-only package rebuilt at the same code: `build-streaming .../atlanta/segments.parquet atl2-pkg
--tile-edges 15000 --workers 2 --memory-mb 800 --national --anchor atlanta=-84.75,33.50,-84.20,34.05
--data-version atlanta-2026-11-18.0`; 68 tiles, 1,010,903 edges, 98 s; then `prepare --workers 2
--bounds-cell 0.02`):
- **Columns:** all 1,010,903 edges were found. `urban`, `inbound`, `dist_core_km`, `length_m`, speed, class,
  flags, bearings and `rev_key` are bit-identical. As before, 1,399 `dst_node_key` values differ at the clip
  boundary.
- **Routes, own snaps:** Atlanta-only (v1 sidecar) and multi-state (v2) give **298 / 298 identical paths and
  bit-identical ETAs**, with 0 snap differences. The same 2 trips fail in both.
- **Routes, replayed snaps:** also **298 / 298 identical**.
- **P8 passes.**

### National projection (*estimate*, not measured)

- **Long trips.** The new fit is 16.3 + 0.077 ms/km (3-run means; pair 3: 14.5 + 0.069). At about 1,300 km,
  that gives 104-116 ms. Allowing for growth beyond the fitted range (to 1,229 km), call it **100-170 ms**
  (before: 180-300).
- **National mean.** With the `trips` mix (35 % local, 35 % regional, 30 % long):
  0.35 x 21.2 + 0.35 x 27.1 + 0.30 x (100-170) is about **47-68 CPU-ms/trip** (before: 75-110).
- **100,000 trips on 2 vCPUs:** 4,700-6,800 CPU-s, so **about 2,350-3,400 s** against G9's 3,600 s (before:
  3,750-5,500 s). G9 on time is now *expected to pass*, with little margin at the top of the range. Local and
  regional trips are now most of the cost, mainly snapping and the endpoint tiles.
- **Bytes.** Long-trip bytes are nearly flat with length (1.74 + 0.0003 MB/km). So a national mean is
  estimated at about **1.8-2.2 MB/trip**: 50-61 MB/s at 100,000 trips/hour (before: about 11 MB/trip and
  300 MB/s). Against 0.5 x a 40 KB QD1 rate of about 100-140 MB/s on this NVMe, that passes narrowly. On a
  quieter disk it passes with margin. G8 depends on the disk class at small reads; report it with step 9.
- **Disk for the national sidecar.** v2 adds about 20 % of the v1 sidecar's bytes: here, 1.89 GB on top of
  9.5 GB. Nationally (package about 39 GB, so about 6.3x this one), that is roughly 12 GB more.
  After conversion, v1's `pages.bin` and `transit.bin` can be deleted: v2 does not read them, and the hard
  links keep snap, bounds and landmarks. But `bounds` (re-preparing the bound graph) needs a v1 sidecar.

## 12. Kernel memory, island trips and path-check reads (WP1)

Same package and v2 sidecar as section 11 (`ms2-pkg`, `ms2-pages-v2`, read-only). The new run adds one file,
`components.bin`, in a separate sidecar directory that hard-links every other file. Details of each change are in
[native/tiles.md](../native/tiles.md).

1. **One bound-graph copy, rounded-down f32 weights (WP1.1).**
   - Before: the bound graph was held twice: the decoded Python arrays plus a scipy CSR, and the Rust copy.
     The budget charged it once.
   - Now Rust holds the only copy. Its weights are rounded *down* to f32, so they are still lower bounds.
     If any weight would round below its landmark floor (`floor(w*16)/16`), the graph stays f64.
   - `OPENNAV_BOUND_WEIGHTS=f64` keeps f64.
   - Bounds or landmarks that do not fit the budget are no longer dropped silently. They raise a `RuntimeWarning`,
     or a `TileError` under `OPENNAV_REQUIRE_BOUNDS=1`.
2. **Weak components (WP1.2, `components.bin`).** These are the edge-level weak components of the search graph.
   A trip whose source and target edges share no component is refused before any page is read. Note that the
   review's proposal, a component id per bound group, cannot do this, because a coarse group can merge an island
   with the mainland.
3. **Reusable query workspace (WP1.3).**
   - `opennav_tiles_v2_reset_v1` reuses one `QueryV2` per thread, and only touched entries are cleared between
     queries.
   - Labels shrink from 48 to 32 B.
   - `resolve_tile` no longer allocates a HashMap per call.
4. **Path check (G4 runtime guard).**
   - `PathChecker` now makes one pass in route order, so each tile is read once per visit instead of twice
     (once for edges, once for turns).
   - `sample:N` checks one route in N, uniformly. Before, the first route of every process was always checked.
     In a short multi-worker run, that cost a long-trip check per worker and dominated the reads.

**Exactness.** On the 2,400 G7a trips, against the base run (`benchmarks.multistate compare`):
- **f32 weights:** 2,395 / 2,395 routable trips identical, `path_diff 0`, `numeric_diff 0`, ETA deviation max 0.
  The same 5 `no_route` trips (ids 75, 1088, 1569, 1677, 2092) are now all refused by components, with 0 page
  bytes. `states` differs on 3 long trips (ids 184, 1276, 1638: +1 to +23 labels), because the f32 bounds are a
  little looser.
- **f64 weights (`OPENNAV_BOUND_WEIGHTS=f64`):** `states` and expansions are identical on all 2,395 trips.
- **Tests:**
  - `tests/test_native_wp1.py`: components refuse exactly the unreachable trips; a reused workspace matches a
    fresh one, including after a search-limit error; f32 matches f64.
  - `tests/test_tile_gates.py`: the one-pass check returns the same messages as the two-pass check on good and
    forged routes.
  - `cargo test` checks that f32 rounds down and that `LabelV2` is 32 B.
  - Full suite: 1,304 passed, 23 skipped.

**Measurement method.** Frozen copies of the code and DLL; interleaved runs in the same order as section 11.

### G7a: three interleaved pairs (2,400 trips, 200 MB page budget)

| Run | Host busy | Mean CPU ms/trip | Local / regional / long ms | p99 latency ms | Cold start | Bytes/trip | Loaded RSS | Peak working set |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| base-1 | 67 % | 39.2 | 25.0 / 32.3 / 63.8 | 149 | 2.5 s | 1,701,731 | 157 MB | 462 MB |
| **new-1** | 51 % | **34.8** | 22.7 / 28.5 / 56.1 | 123 | 2.7 s | 1,699,747 | **120 MB** | **420 MB** |
| base-2 | 45 % | 37.5 | 24.7 / 30.7 / 60.3 | 132 | 2.4 s | 1,701,731 | 157 MB | 461 MB |
| **new-2** | 44 % | **33.2** | 21.3 / 27.1 / 54.1 | 127 | 2.8 s | 1,699,747 | 121 MB | 422 MB |
| base-3 | 44 % | 34.6 | 21.9 / 27.7 / 57.4 | 125 | 2.2 s | 1,701,731 | 157 MB | 462 MB |
| **new-3** | 42 % | **34.1** | 22.2 / 28.1 / 54.8 | 120 | 2.3 s | 1,699,747 | 120 MB | 420 MB |

- **Base** is `4a30515` (#126). #122, which landed while this work was in progress, does not touch the kernel.
- **Mean CPU** is 37.1 → 34.0 ms/trip (about −8 %). Long trips are 60.5 → 55.0 ms (about −9 %). In pair 3, the
  least loaded pair, the mean gain is only 1.5 %, so read the CPU gain as about 2-9 %.
- **Bytes per trip** change by −2 KB: the 5 refused trips no longer read pages.
- **Memory:**
  - Resident memory after load falls by 37 MB. That is the second bound-graph copy plus f32 weights. The bound
    graph is now 23.7 MB in memory (4.4 MB of it landmarks), against about 61 MB before (`bounds.bin` itself is
    28.4 MB).
  - The peak working set falls by 41 MB.

### Stress set (60 adversarial trips, `stress-trips.csv`: 20 coastal long, 20 into islands, 20 out of islands)

| | Base | New |
|---|---:|---:|
| island_in, mean / max CPU ms | 85.9 / 1,297 | **11.7 / 16** (all 20 refused, 0 page bytes) |
| island_out, mean CPU ms | 39.1 | **8.6** (all 20 refused, 0 page bytes) |
| coast long (1,154-1,391 km, run alone), mean CPU ms, 2 runs | 207.0 / 206.2 | 194.5 / 193.0 |
| coast long, bytes/trip | 3.41 MB | 3.41 MB |
| mixed run: bytes/trip | 2.28 MB | 1.31 MB |

- **The 1,297 ms trip** was one island trip that read 36.6 MB before failing.
- **Coast runs** were run alone because, in a mixed run, island trips no longer warm the LRU for them.

### Routing reads with two workers (`opennav tiles measure --meter none`, 200 G7a trips, 150 MB budget)

| | Base (`ef61629`, #122) | New |
|---|---:|---:|
| routing bytes, worker 0 / worker 1 | 303 / 774 MB | 225 / 214 MB |
| **bytes per trip** | **5.38 MB** | **2.19 MB** |
| package tile reads (path check) | 1 check per worker (first route) | none (200 < 1000 routes) |
| mean CPU ms/trip | 45.1 | 35.8 |

- **Per-file attribution (new):**

  | File | Share of new reads |
  |---|---:|
  | `pages.bin` | 38 % |
  | `transit.bin` | 33 % |
  | `details.bin` | 16 % |
  | `snap.bin` | 12 % (about 125 KB per snap with v1 snap blocks) |

  It is reported in `file_io_routing.by_file`.
- **One check of a long trip:**
  - 5 coastal trips of 1,150-1,390 km read 1,304 tiles (4.80 GB) with the two-pass check through its 16 MB cache,
    and 654 tiles (2.41 GB) with the one-pass check. That is about 480 MB per checked long trip.
  - At `sample:1000`, that is about 0.5 MB per trip for a long check, amortized.
  - With `all` (tests, gate runs), each long trip still reads its tiles once.

### National projection (*estimate*, not measured)

- **Memory per worker.**
  - The bound graph scales with groups; assume about 6.3x this package, as in section 11.
  - That is about 150 MB in Rust for bounds and landmarks, against about 385 MB before (two copies plus scipy).
    About 235 MB less per worker.
  - Per-query scratch:
    - Before: about 17 B per bound group, allocated per trip. That is about 7 MB per trip at about 435 k groups.
    - Now it is allocated once per thread and cleared in O(touched).
- **CPU.** About −2 to −9 % on section 11's national mean of 47-68 ms gives about **44-66 CPU-ms/trip**. Island
  and ferry-cut trips are refused in about 10 ms, so the tail is better. 100,000 trips on 2 vCPUs: about
  2,200-3,300 s.
- **Bytes.**
  - Unchanged for routed trips: about 1.8-2.2 MB/trip.
  - The path check adds about 0.2-0.5 MB/trip, amortized at `sample:1000`. Before, it added twice that, plus one
    forced check per worker.
- **Disk.** `components.bin` is about 333 KB here and about 2 MB nationally. It takes 28 s to prepare here and
  about 3 min nationally.

### Linux CI: Atlanta G6 (`measure-atlanta` label on #127)

The G6 runs were 2 workers, 32 MB cache, 350 MB cap, `--require-bounds`, and the v1 sidecar that CI prepares
(with `components.bin`).

| | #122 (run 50204447327) | #127 (run 50212859268) |
|---|---|---|
| `memory.peak`, 3 runs | 136.7 / 133.7 / 134.2 MB | **132.2 / 130.4 / 130.7 MB** |
| logical routing bytes, run total (`file_io_routing`) | 418.7 MB | **253.6 MB** (`pages.bin` 193.5, `transit.bin` 53.9, snap order 6.0) |
| ledger peak lines: `overlay` / `path_check` / `pages` / `snap_index` | 7.9 / 18.0 / 33.8 / 7.3 MB | 3.3 / 0 / 43.4 / 13.4 MB |
| physical reads per trip (`io.stat`) | 4.30 MB | 5.35 MB |
| CPU-ms per trip | 16.2 | 8.3 |
| runner CPU, uncached disk rate | Xeon Platinum 8573C, 255 MB/s | Xeon 6975P-C, 1,730 MB/s |

- **Peak.** G6 passes in both. The peak is 3.8 MB lower in the new run.
- **Ledger lines.**
  - The `path_check` line is gone: no route is checked in 100 trips at `sample:1000`.
  - `overlay` is the single f32 bound-graph copy.
  - `pages` and `snap_index` grew. The likely cause is that, with no path check, the page and snap LRUs keep more
    of their budget filled at the peak sample. This is not verified.
- **Different runners.** The two runs ran on different runner hardware, so **CPU and physical reads are not
  comparable**:
  - CPU halved with the faster CPU.
  - Physical reads include block-layer readahead, which depends on the device. The logical reads, which the code
    controls, fell by 39 %.
  - A same-runner A/B was not available. The job does not run the previous commit.

## 13. Worker threads and one shared page cache (WP2.2)

`--worker-mode threads` (`opennav tiles measure`, `opennav.measure`, `opennav.tiles.batch`) loads the engine
once. Each worker thread routes with its own `thread_router()`, and by default all threads share one page cache of
`workers x --cache-bytes` (`thread_router(shared_cache=True)`; design in [native/tiles.md](../native/tiles.md),
"Threads"). Every run below gave the same output SHA-256 in both modes.

**Sidecar for the Windows runs.** `ms2-pages-v2` (read-only) has v1 snap blocks: snapping in Python, under the
GIL. The national run will use native snapping (snap v2, #124), so these runs use a scratch copy,
`wp22/pages-v2s`. It hard-links `ms2-pages-v2`'s files and adds a v2 `snap.bin` (`python -m benchmarks.snap_v2
sidecar ...`, 34 s, 1.94 GB against 7.10 GB for v1) and `components.bin` (`python -m benchmarks.multistate
components ...`). The index is rewritten, and nothing in `ms2-pages-v2` changes.

### Windows: Job Object, 2 CPUs, 1 GB, 2,400 G7a trips (three interleaved runs each)

Command: `opennav tiles measure --meter job --cpus 2 --memory-max 1000000000 --engine native-tiles --package
ms2-pkg --pages wp22/pages-v2s --trips g7a-trips.csv --workers 2 --chunk 100 --require-bounds --cache-bytes B
--worker-mode M`. The host is shared, so wall times vary by about ±5 % from run to run. All 9 outputs are identical.

| | route wall (3 runs) | CPU ms/trip (all trips) | page bytes read/trip | peak job commit |
|---|---|---:|---:|---:|
| processes, 150 MB each | 38.5 / 36.9 / 36.8 s | 29.3-30.0 | 1.231 MB | 532-544 MB |
| **threads, one 300 MB cache** | 37.5 / 39.3 / 38.2 s | 27.0-28.8 | **1.066 MB** (−13 %) | **465-467 MB** (−70 MB) |
| threads, one 150 MB cache | 43.8 / 41.9 / 40.8 s | 29.0-30.3 | 1.303 MB (+6 %) | **287 MB** (−252 MB) |

- **Wall time.** Mean 37.4 s for processes against 38.3 s for threads (+2.5 %, within the host's noise).
  Ledger steady difference: −0.10 to −0.11 for processes, −0.08 to −0.09 for threads (Windows commit, no glibc).
- **Bytes and memory.** Threads read 13 % fewer page bytes than processes at the same total budget, because the
  two threads share their cache. Memory is 70 MB lower: one interpreter and one bound graph instead of two.
- **Smaller budget.** Halving the shared budget saves another 180 MB of peak. It costs about 6 % more bytes and
  about 13 % more wall time.
- Per-trip CPU in thread mode is thread CPU (`time.thread_time`). Time a thread spends waiting for the GIL is
  not in it, which is why the wall times stay level while thread CPU per trip is lower.

### Linux CI: Atlanta, qualifying cgroup (`measure-atlanta` on #131)

Run 50229941594 (the final configuration; Linux thread mode runs with `MALLOC_MMAP_THRESHOLD_=131072`, see below).
G6 is 64 tiles, 100 trips, 2 workers, 32 MB cache per worker, a 350 MB cap and `--require-bounds`.

| | route wall | CPU ms/trip | logical routing bytes | physical bytes/trip | `memory.peak` | ledger steady |
|---|---|---:|---:|---:|---:|---:|
| G6 processes (3 runs) | 0.89-0.90 s | 14.2 | 256.2 MB | 2.70 MB | 129.0-133.2 MB | −0.08 to −0.09 |
| **G6 threads, mmap pinned (3 runs)** | 0.90-0.91 s | 14.5 | **191-195 MB** | **2.04-2.08 MB** | **99.1-100.1 MB** | −0.06 to −0.07 |
| G6 threads, glibc default | 0.83 s | 13.1 | 193.7 MB | 2.07 MB | 113.5 MB | −0.22 (fails) |
| G6 threads, `MALLOC_ARENA_MAX=1` | 0.83 s | 13.1 | 193.7 MB | 2.07 MB | 107.3 MB | −0.16 (fails) |
| G6 threads, own 32 MB cache each | 0.91 s | 14.1 | 251.1 MB | 2.65 MB | 107.5 MB | −0.16 (fails) |
| 2,000 trips, processes (2 runs) | 13.21 / 13.23 s | 11.4 | 2,871 MB | 1.51 MB | 176 MB | −0.13 |
| 2,000 trips, threads, glibc default | 12.81 / 12.73 s | 10.7 | 2,105-2,135 MB | 1.12-1.14 MB | 175-181 MB | −0.36 (fails) |
| **2,000 trips, threads, mmap pinned** | 13.67 / 13.75 s | 11.7 | 2,116-2,127 MB | **1.13 MB** | **136-138 MB** | −0.08 to −0.09 |

- **Bytes.** The shared cache cuts logical and physical reads by 24-26 %. With a cache per thread there is no
  such cut (−2 %), so the gain is the shared LRU's.
- **Memory.** Thread-mode G6 peaks 30 MB lower (−23 %); at 2,000 trips, 39 MB lower (−22 %).
- **Wall time.** With the mmap threshold pinned, G6 wall is the same and 2,000 trips take 3.7 % longer. Without
  it, threads are 3-8 % faster than processes, but they hold more memory and fail the ledger rule.
- **Why the mmap threshold.** glibc gives each thread a malloc arena. The arenas keep freed large blocks (page
  reads, numpy buffers) as anon memory, which no ledger line sees: thread-mode G6 then fails the ledger rule
  (steady −0.22, against −0.08 for processes), and its peak is 14 MB higher. `MALLOC_MMAP_THRESHOLD_=131072`
  returns blocks of 128 KiB and more to the OS. Then the rule passes and the peak falls, but CPU per trip rises
  9-10 % (G6 13.1 → 14.5 ms, 2,000 trips 10.7 → 11.7 ms): more `mmap`/`munmap` calls and page faults.
  `MALLOC_ARENA_MAX=1` helps only part of the way.
- An earlier run (50228464118, glibc default in thread mode, on a faster runner) showed the same pattern.
  - G6: 0.59-0.61 s against 0.64-0.65 s, and 113-115 MB against 130-133 MB.
  - 2,000 trips: 8.53 / 8.62 s against 8.95 / 9.09 s.
  - Its 2,000-trip *process* runs failed the ledger rule too (−0.18), so unaccounted anon grows with trips in
    either mode.

### Eviction order (review WP1.4: "hot origin pages are evicted before cold transit entries")

The review describes `trim` correctly: every unpinned decoded page went before any transit entry. A single LRU
across both kinds (`OPENNAV_PAGE_EVICTION=lru`) is implemented. It is **not the default**, because it is not
better everywhere:

| Setting | pages-first (default) | lru |
|---|---:|---:|
| multi-state, 2 processes, OD schedule (page bytes read/trip) | 1.23 MB | **1.13 MB** |
| multi-state, 2 threads, one 300 MB cache, OD | 1.07 MB | **0.86 MB** |
| multi-state, 1 thread, input order, 1,200 trips (total) | **1.91 GB** | 2.21 GB |
| Atlanta G6, processes (logical routing bytes) | **256.2 MB** | 301.8 MB |
| Atlanta G6, threads | **191-195 MB** | 212.9 MB |

The review's expected gain ("+15-25 % higher hit rate") holds on the multi-state package under the OD schedule.
It does not hold on Atlanta or in input order. Routes are identical under either order (tested). A national A/B
on a trip sample is the way to choose (hand-off).

### What still holds the GIL

`python -m benchmarks.multistate gil ms2-pkg wp22/pages-v2s g7a-trips.csv OUT --limit 1200 --warm 200` times one
thread (1,000 trips after 200 warm-up trips) with every native entry point, file read and SHA-256 wrapped:

| Wall per trip | Native calls (GIL released) | File reads | SHA-256 | **Rest (holds the GIL)** |
|---:|---:|---:|---:|---:|
| 31.6 ms | 16.5 ms | 2.1 ms | 1.8 ms | **11.1 ms (35 %)** |

- **An upper bound.** Some numpy calls also release the GIL, so 35 % overstates the share. Amdahl's law with
  35 % predicts 1.48x for 2 threads. Measured unconstrained on this 8-core host (`threads --threads 1 2 4
  --shared-cache`, 1,200 trips, two runs each): **1.80x / 1.71x at 2 threads, 2.43x at 4**. Outcomes were
  identical to the 1-thread run.
- **Where the held time goes.** cProfile shows no single hot spot: the unpack glue (`_unpack_compact`,
  `_unpack_v2`, `EdgeRef` lists), detail and unpack block fetches, JSON chunk headers (`tile_layout`), cache
  bookkeeping, and small numpy calls.
- **Nothing was moved native.** At 2 vCPUs, threads already match processes on wall time, and the GIL is not
  what limits G9. The next step is WP1.4's native chunk I/O and one-call unpack (binary headers, Rust cache);
  it is still open.

### Recommendation for the national run (#52, G9: 100,000 trips, ≤ 3,600 s, 2 vCPUs, ≤ 1 GB)

Use **threads with one shared cache**:

```sh
MALLOC_MMAP_THRESHOLD_=131072 python -m opennav tiles measure --meter cgroup --engine native-tiles \
  --package us-pkg --pages us-pages-v2 --trips us-trips.csv --workers 2 --worker-mode threads \
  --thread-cache shared --chunk 500 --cache-bytes 150000000 --memory-max 1000000000 --require-bounds \
  --disk-read-mb-s <measured rate> --report us-g9.json
```

The sidecar should have v2 snap blocks and `components.bin`.

- **Time.** Measured within −8 % to +4 % of processes (Windows +2.5 %; Linux 0 to +3.7 % with the mmap pin, −3 to
  −8 % without).
  On the national projection of 2,200-3,300 s (*estimate*), the worst case is about 3,430 s.
- **Memory.** The national bound graph and landmarks are about 150 MB per copy (*estimate*, section 12). Process
  mode holds two copies, thread mode one, and one interpreter instead of three. On the multi-state package, where
  a copy is 24 MB, threads saved 70 MB (measured). Nationally the saving should be about 70 + 126 ≈ 200 MB
  (*estimate*).
- **Reads.** 13-25 % fewer bytes per trip (measured), which is margin for G8.
- **If G9's time is the binding constraint and memory is not:** run threads without the mmap pin (3-8 % faster
  than processes, 7-10 % faster than with the pin). The ledger rule then fails: the arenas' retained blocks are
  real RSS that no ledger line owns.

## 14. Search scratch, error kinds and allocator settings (review 2 WP-A)

Review 2 (`neon-review-2.md`, priorities 2, 3 and 5) proposed these changes from reading the code. Each one was
checked against the code and measured; where the review was wrong, it says so below. **Routes are unchanged:**
`benchmarks.multistate compare` against the base (`bdade40`, #131) gives 2,395 / 2,395 identical G7a trips
(`path_diff 0`, `numeric_diff 0`, ETA deviation max 0) in each of 5 pairs, and 40 / 40 on 40 coast-to-coast trips
(1,154-1,392 km, `multistate stress --coast 40 --islands 0 --coast-min-km 1000`) in each of 2 pairs.

| Change | Code | Measured here | Review's claim |
|---|---|---|---|
| Labels in 512 KiB slabs, not a doubling `Vec` | `transit.rs` `Labels` | peak scratch per thread 24.1 → **15.2 MB** (−37 %) | right on Windows (see below); the "402 MB transient" is a commit-charge effect |
| One label per ghost slot (cheaper arrival overwrites it) | `arrive_at_ghost`, `QItem.seq` | states −9.8 % (long trips −12.4 %, max 308,078 → 260,388); expansions −2.9 % | **wrong size:** it estimated −35 to −50 % |
| `scratch` ledger line = current workspace size | `native.py` `_note_scratch` | line peak per process unchanged in kind; steady comparison see below | **wrong direction on Windows** |
| Page budget charged the graph's memory size | `native.py` | 32.8 → 24.1 MB charged; page cache +9.1 MB; logical bytes/trip −1.1 % | right |
| `NoRouteError(SnapError)` | `keys.py`, `native.py`, `router.py` | Atlanta 2,000 trips: `SnapError` 29 → `NoRouteError` 25 + `SnapError` 4 | right |
| `TileRoute.edges` as an `EdgeList` (arrays) | `router.py`, `native.py` | 0.52 ms per trip at the mean 372 edges, 4.2 ms at 3,000 (micro-benchmark) | right |
| Ledger: v2 snap entries, native snap reader | `ledger.py`, `native.py` | `index` +0.43 MB, `snap_index` +0.38 MB | right (smaller than its ~4.5 MB national estimate scales to here) |
| `OPENNAV_MALLOC_TRIM` (glibc `malloc_trim`) | `ledger.py`, `workload.py` | Linux A/B below | partly: passes the ledger rule at lower CPU, but the peak is higher |

### Labels: slabs and one label per ghost slot

- **The doubling `Vec`.** `QueryV2::labels` grew by doubling: up to twice the labels it used, and, crossing 2^22
  labels (32 B each), a reallocation that held 134 MB and 268 MB at once. On Windows the Job Object charges the
  whole capacity as commit, so this is the 201 MB allocation that failed national run A. On Linux the review
  overstates it: glibc moves a large block with `mremap` (no copy), and a cgroup charges only the pages written,
  not the capacity. Slabs remove it on both: a query holds its labels plus less than one 512 KiB slab, and the
  next query frees every slab beyond the first eight (4 MB). A 2 MiB slab was tried first; it raised a small
  query's scratch by 1 MB (Atlanta G6 2.3 → 3.3 MB), so the slab is 512 KiB.
- **Ghost labels (verified).** `arrive_at_ghost` pushed a new label and counted a state for every cheaper arrival
  at a ghost slot it had already seen, and the dearer label's queue entry was still expanded. Now the slot's
  label is overwritten in place, as `sweep_core` does for core nodes. That is exact because the cheaper arrival
  sits in the same tile queue and pops first, so every relaxation of the dearer one fails. Tile queues broke cost
  ties by label number, which in-place reuse shifts; queue entries therefore carry the creation number the label
  would have had before (`QItem.seq`), and the pop order is unchanged. Every kernel counter other than labels,
  states and expansions (groups settled, bound arcs, sweeps, exit scans, key resolutions) is identical on all
  2,395 trips, and `states_before = states_after + ghost_reuses` on each one.
- **Why the saving is 10 %, not 35-50 %.** The review inferred duplication from national long trips having more
  states (977 k) than expansions (858 k). But `states` also counts the start and goal tiles' local search states
  and every frontier label that is never expanded: here a local trip has 12,426 states but only 2,507 labels.
  Measured per class: local −1.9 %, regional −5.8 %, long −12.4 % of states. National long trips sweep each tile
  6-7 times on 0.05° bounds, so their share may be higher; **not measured** (no national package on this host).

### Peak memory and the ledger (Windows Job Object, 2 CPUs, 1 GB, 2 threads, one 300 MB cache, 2,400 G7a trips)

Same command as section 13 (`wp22/pages-v2s`), base and new interleaved, three runs each. The host was shared with
other agents at 50-100 % CPU load throughout, so **wall times and CPU per trip are not comparable** here (route wall
56-123 s against 37-39 s in section 13).

| | peak job commit | ledger steady | `scratch` line (steady / line peak) | peak scratch per thread | page cache (steady) |
|---|---:|---:|---:|---:|---:|
| base, 3 runs | 465.4-469.7 MB | −0.086 to −0.091 | 48.5 / 48.5 MB | 24.1 MB | 248.4-248.8 MB |
| **new**, 3 runs | 471.4-474.2 MB | **−0.147, −0.147, −0.160** | 16.8-17.6 / 27.6-28.1 MB | **15.2 MB** | 257.7-258.3 MB |

- **Peak.** New peaks 2-9 MB higher. The page cache holds 9.1 MB more (the budget no longer charges the 8.7 MB the
  bound graph does not hold), which more than offsets the 9 MB smaller scratch per thread. The multi-state package
  has short searches (at most 250 k labels); nationally, with millions of labels, the scratch saving dominates.
- **Ledger.** The review said the high-water `scratch` line guaranteed a failing steady comparison. On Windows it
  was the other way round. The latched line overstated scratch at the steady reading by about 31 MB, and that hid
  part of a gap that no ledger line explains: process commit minus ledger is 65-71 MB at the steady reading in
  both versions. With the honest line, the gap shows: −0.147 to −0.160 against the 15 % rule (two runs pass by
  0.003, one fails). Windows returns freed heap blocks of 64 KiB and more to the OS (checked), so this is not
  retained scratch. A single-thread probe found about 62 MB of growth during 1,200 routes that the ledger does not
  see, of which about 15 MB is Python's small-object arenas; the rest is not attributed. On the qualifying Linux
  meter nothing changed (next table: −0.04 to −0.11 for both versions).
- **Outputs.** Each version gave one output SHA-256 over its three runs. The two differ only in the 5 no-route
  rows, whose error text is now `NoRouteError: ...` (0 rows differ after mapping it back).

### Kernel and CPU (single thread, `benchmarks.multistate native`, 2,400 G7a trips, 200 MB cache)

| | CPU ms/trip, 5 pairs (base → new) | states mean / max | labels max | peak working set |
|---|---|---:|---:|---:|
| base | 39.8, 41.4, 38.2, 40.7, 37.7 | 36,922 / 308,078 | 295,901 | 306.8-308.9 MB |
| new | 39.4, 38.0, 40.4, 40.4, 38.5 | **33,314 / 260,388** | **249,650** | 306.0-318.4 MB |

- **CPU** is unchanged within the host's noise (the last two pairs ran concurrently, so both saw the same load:
  −0.7 % and +2.1 %). The first "new" run used the 2 MiB slabs and the old Python side (old budget charge: its
  peak working set is the 306.0 MB). Latency p95 / p99 of the concurrent pairs: base 131.0 / 199.1 and 120.1 /
  192.8 ms, new 134.8 / 208.2 and 115.0 / 191.9 ms: the host's load, not the code.
- **Coast-to-coast** (40 trips): states mean 167,666 → 144,446 (−13.8 %), max 372,983 → 317,078; CPU 128.1 /
  128.5 → 130.1 / 130.1 ms (noise); peak working set 176.4-176.7 → 169.7-169.8 MB.
- **Logical bytes per trip:** 1,701,731 → 1,683,411 (−1.1 %), from the larger page cache.
- **Lazy edges.** The measure workload keeps only distance and duration, so `EdgeRef` objects are no longer
  built for 999 of 1,000 routes (the path check reads the 1,000th). Building them cost 0.55 ms for 372 edges, 1.27
  ms for 908 (this package's p95) and 4.3 ms for 3,000, against 0.03-0.09 ms for the arrays; all of it held the
  GIL. `benchmarks.multistate native` reads every route's keys, so its CPU does not show this.

### Linux CI: allocator A/B and base vs new (Atlanta, qualifying cgroup, thread mode, one shared cache)

A temporary workflow on this branch (runs 50237218391 and 50238727387, same runner per run, page cache dropped
before each run) measured G6 (100 trips, 350 MB cap) and 2,000 sampled trips (1 GB cap), two runs per setting.
Run 50238727387 (the 512 KiB slabs) had a slower runner than 50237218391, so compare within a run only.

| 2,000 trips, run 50238727387 | `memory.peak` | ledger steady | CPU ms/trip | route wall |
|---|---:|---:|---:|---:|
| base, `MALLOC_MMAP_THRESHOLD_=131072` | 137.1 / 138.1 MB | −0.042 / −0.088 | 11.82 / 11.71 | 13.71 / 13.65 s |
| **new**, `MALLOC_MMAP_THRESHOLD_=131072` | 139.7 / 120.9 MB | −0.109 / −0.109 | **11.54 / 11.51** | **13.26 / 13.19 s** |
| new, glibc defaults | 172.8 / 174.2 MB | −0.367 / −0.384 (fail) | 10.64 / 10.60 | 12.39 / 12.33 s |
| new, `OPENNAV_MALLOC_TRIM=10` | 145.1 / 146.8 MB | −0.125 / −0.152 (fail) | 11.17 / 11.19 | 13.09 / 13.01 s |
| new, `OPENNAV_MALLOC_TRIM=25` | 151.9 / 153.1 MB | −0.125 / −0.135 | 10.93 / 10.95 | 12.82 / 12.76 s |
| new, `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=25` | 137.0 / 155.0 MB | −0.081 / −0.092 | 10.98 / 11.14 | 12.77 / 13.00 s |
| new, `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=100` | 169.7 / 166.7 MB | −0.081 / −0.091 | 10.81 / 10.77 | 12.56 / 12.47 s |
| **new, `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500`** | **175.5 / 173.4 MB** | **−0.082 / −0.083** | **10.72 / 10.61** | **12.46 / 12.38 s** |

| G6, run 50238727387 | `memory.peak` | ledger steady | CPU ms/trip |
|---|---:|---:|---:|
| base, mmap pinned | 100.4 / 98.8 MB | −0.060 / −0.061 | 14.46 / 14.37 |
| new, mmap pinned | 100.3 / 100.3 MB | −0.063 / −0.066 | 14.48 / 14.26 |
| new, glibc defaults | 113.5 / 113.0 MB | −0.187 / −0.222 (fail) | 13.03 / 13.09 |
| new, `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500` | 113.1 / 114.1 MB | −0.037 / −0.037 | 13.11 / 13.18 |

- **Base vs new (mmap pinned):** CPU −2.0 % and route wall −3.3 % at 2,000 trips in run 50238727387; in run
  50237218391 they were level (6.63 / 6.72 against 6.71 / 6.69 ms). G6 is level in both. Peak and steady are
  within run-to-run spread. Atlanta's searches are small (scratch peak 2-4 MB), so the slab and ghost changes
  barely show; the lazy edges are the likely source of the 2 %. All outputs of a version are identical, and new
  equals base after mapping `NoRouteError` back (0 differing rows of 2,000 and of 100).
- **Allocator.** Every `malloc_trim` setting passes the steady rule except trim every 10 trips (one run −0.152).
  `MALLOC_ARENA_MAX=2` with a trim every 500 trips passes with the most margin (−0.08) at **7.5 % less CPU and 6 %
  less route wall than the mmap pin** (10.66 against 11.53 ms; 12.42 against 13.23 s). Its peak is glibc's
  default peak: **35-45 MB (about 30 %) higher** at 2,000 trips and 13 MB at G6. Trimming more often lowers the
  peak only partly and costs most of the CPU gain: every 10 trips (201 calls, 0.23 s) still peaks 146 MB at
  11.18 ms. `MALLOC_ARENA_MAX=2` alone fails (−0.34 / −0.35 in run 50237218391). A trim costs about 1-3 ms
  here.
- **The steady rule passes partly by construction:** the last trim runs just before the steady reading, so the
  arenas' retained blocks are gone at the reading; between trims they are real RSS, which is why the peak is
  higher. The peak, not the steady reading, is what G9 caps.

### Recommendation for G9 (#52)

By the rule set for this work (adopt the setting that passes the ±15 % ledger rule at lower CPU), use
`MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500` instead of `MALLOC_MMAP_THRESHOLD_=131072`:

```sh
MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500 python -m opennav tiles measure --meter cgroup --engine native-tiles \
  --package us-pkg --pages us-pages-v2 --trips us-trips.csv --workers 2 --worker-mode threads \
  --thread-cache shared --chunk 500 --cache-bytes 150000000 --memory-max 1000000000 --require-bounds \
  --disk-read-mb-s <measured rate> --report us-g9.json
```

- **Gain:** about 6-7 % of route wall (measured on Atlanta; *estimate* nationally: 200-350 s of a 3,500-5,500 s
  projection).
- **Cost:** a peak about 30 % above the mmap-pinned peak on Atlanta. The national cost is **not measured**; the
  arenas keep the largest transient working set of each thread between trims, which grows with page size and
  search size. If the national 2,000-trip check shows less than about 150 MB of headroom under 1 GB, keep
  `MALLOC_MMAP_THRESHOLD_=131072` (memory over CPU). Run both on the national sample before the 100,000-trip run.
- The `measure.yml` G6 gate runs keep the mmap pin; that file belongs to another work package.

### What did not change

- The default `max_states` stays 5,000,000 (review priority 5 suggested 10,000,000; that would move G9's goalpost).
  The saving above lowers states instead. Whether it is enough for the 206 national `SearchLimitError` trips is
  **not measured**: they are rush-hour trips of 2,591-3,732 km, and this host has no national package.
- The review's `NoRouteError` table attributes 964 national errors to fragments and one-way traps. That breakdown
  was not re-derived here; the new error kind makes it visible in the next national report.

## 15. Pipeline: direct-v2 preparation, parallel conversion, streaming snap-order, CI on v2 (WP-D, #132)

Review round 2 (Priority 6, WP-D) asked for four things: a compact (v2) sidecar without the v1 detour, a parallel
`convert_sidecar`, `prepare_bounds` on a v2 sidecar, and a snap-order sidecar for packages from `build-streaming`.
All four are exact. Every new path writes **the same bytes** as the old one, checked by SHA-256 on real data and
in tests. No routing code changed.

**What changed**
- `prepare_pages(..., compact_pages=True)` (`multistate prepare --compact`, `native_tiles_atlanta prepare
  --compact`) writes the v2 sidecar directly: no v1 `pages.bin` or `transit.bin`. Pages and detail blocks are
  compacted per tile; detail offsets are 16 bytes per edge, so they are known in advance. Bounds and transit
  cores read the v2 pages back through `compact.expand_page`. A page without traffic has dropped its four traffic
  columns; they come back as zeros, which give the same bytes (every factor is `1 + 0 * x == 1`, and the all-zero
  affine columns are not stored in v2).
- `convert_sidecar(..., workers=N)` (`multistate compact --workers N`): pages and transit chunks are compacted
  in N processes and written in tile order. Each core is made with its unpack blocks at offset 0; `rebase_core`
  then rewrites only the `ub_off` values.
- `prepare_bounds` reads v1 or v2. It is still the same scipy algorithm (WP-B replaces it), fed by the same reader.
- `build-streaming --snap-order` (docs/tile-usage.md): the snap-order sidecar without the monolithic graph.

**Measured.** Windows laptop, 8 cores, NVMe. The host was shared with other agents' benchmarks: system CPU was
87-100 % busy during every run below, so the times are contended and only the interleaved pairs compare.

| What | Result |
|---|---|
| ms2 `convert_sidecar`, 1 vs 4 workers (interleaved: 1, 4, 1, 4) | **154 / 191 s vs 55.6 / 49.5 s** (2.8-3.9x); CPU 137-145 s vs 159-161 s; 310 MB private per process |
| ms2 conversion outputs | all 4 byte-identical, and identical to the existing `ms2-pages-v2` (made 2026-12-17 by the serial code) |
| ms2 `prepare_bounds` 0.02°, 4 workers, on v2 vs v1 (one run each) | 116 s vs 93 s; `bounds.bin`, `landmarks.bin` and both indexes identical to the original ms2 files |
| ms2 v1 prepare (4 workers, this tree) + conversion (4 workers) | 742.6 s + 60.1 s = 802.7 s; CPU 2,380 + 154 s; sidecar dirs 4.1 GB (v1) + 1.8 GB (v2's own files) |
| ms2 direct-v2 prepare (4 workers; one run each, not interleaved) | **848.0 s**, CPU 2,517 s, 747 MB peak tree RSS; 3.3 GB on disk; **all 8 files identical** to prepare + conversion |
| Atlanta (64 tiles), 4 workers: v1 prepare / conversion / direct-v2 | 41.3 s / 4.1 s / 42.7 s; direct = prepare + conversion on all 8 files |
| Atlanta streaming snap-order vs `write_snap_order(build_graph(parquet))` | index and all 64 files identical (4,043,612 B); tiles and manifest unchanged |
| Atlanta builder, snap-order off / on (interleaved, 4 workers) | 43.7 / 36.3 s off, 52.8 / 40.8 s on (noise: the map stage, which the change does not touch, varied 24-39 s); stage 3 spills +4.05 MB (4 B/edge); worker peaks 209-217 MB either way |
| `build_graph` for the same snap-order (the old way) | 198 s, 2.09 GB peak |

**Linux CI** (`measure-atlanta`, run 50240834880, on the direct-v2 Atlanta sidecar). The direct sidecar equals a
v1 prepare plus a 2-worker conversion on all 8 files (`diff` of SHA-256 lists). CI prepare took 56.8 s direct
and 57.4 s for v1. The table compares with #131's v1 run (section 13). That was a different day and possibly a
different runner, so the bytes are the comparable column.

| | route wall | CPU ms/trip | logical routing bytes | physical bytes/trip (G8) | `memory.peak` | ledger steady |
|---|---|---:|---:|---:|---:|---:|
| G6 processes, v2 (3 runs) | 0.84-0.85 s | 10.6 | 164.8 MB | **1.85 MB** (51.4 MB/s, ratio 0.195) | 130.4-130.5 MB | −0.09 |
| G6 processes, v1 (#131) | 0.89-0.90 s | 14.2 | 256.2 MB | 2.70 MB | 129.0-133.2 MB | −0.08 to −0.09 |
| G6 threads, mmap pinned, v2 (3 runs) | 0.83-0.86 s | 10.7-11.2 | 128.7-129.5 MB | **1.47 MB** (40.9 MB/s, ratio 0.155) | 100.9-101.7 MB | −0.09 to −0.10 |
| G6 threads, mmap pinned, v1 (#131) | 0.90-0.91 s | 14.5 | 191-195 MB | 2.04-2.08 MB | 99.1-100.1 MB | −0.06 to −0.07 |
| 2,000 trips, processes, v2 (2 runs) | 11.85 / 11.48 s | 8.4-8.8 | 1,748 MB | 0.99 MB | 181 MB | −0.17 to −0.18 (fails) |
| 2,000 trips, threads, mmap pinned, v2 (2 runs) | 11.68 / 11.99 s | 8.8-9.1 | 1,570-1,578 MB | 0.89 MB | 145 MB | −0.15 (one fails, one passes) |

- Every G6 gate run passed (`pass (qualifying cgroup v2 measurement)`). The output SHA-256 is `46f239fd…` in
  every G6 variant, the same as the v1 runs of sections 12-13: the same routes.
- **Bytes:** v2 reads 31-36 % fewer physical bytes per trip than v1 in G6, which is the compact format's gain
  (section 11), now measured on the Linux gate. CPU per trip is also lower, but runner speed differs between the
  two runs (*not attributed*).
- **Ledger, an open item:** at 2,000 trips on v2 the ledger undercounts anon by 15-23 %, against 8-13 % on
  v1 (#131). Those are A/B runs, not gates. The v2 reader's detail and unpack-block buffers are a likely owner
  (*hypothesis, not measured*).
- **After merging WP-A (#133)** (run 50245301357, same job, v2): all six G6 gate runs pass again. Peaks are
  131.4-131.8 MB for processes and 100.8-101.7 MB for threads, steady −0.09 to −0.11, and 1.83 / 1.44 MB/trip
  (G8 ratio 0.195 / 0.153). The G6 output SHA-256 is now `575e8e8d…`, because WP-A reports the one failed trip
  as `NoRouteError` instead of `SnapError`; v2 alone kept `46f239fd…`. The 2,000-trip runs still fail the ledger
  rule (steady −0.16 to −0.24), so WP-A's scratch ledger does not close this gap.

**Direct-v2 is a disk saving, not a time saving.** On ms2 it used the same CPU as prepare + conversion (2,517 s
against 2,534 s). Its wall time was 5.6 % longer, in one contended run each. The work is the same: the v1 page is
still encoded per tile, and bounds and transit cores then read v2 pages plus details instead of v1 pages. What it
saves is the v1 `pages.bin` and `transit.bin` (2.4 GB on ms2) and the conversion step.

**National effect (*estimate*, not measured).** The national v1 prepare took 29.4 min (14 workers) and wrote
13.6 GB `pages.bin` + 3.7 GB `transit.bin`, which are only an intermediate for v2. Direct-v2 should take about
that long, without the 17.3 GB intermediate or the conversion. If v1 is still wanted, a 14-worker conversion
should take a few minutes instead of the ~40 min estimated for one process (ms2 scaled 2.8-3.9x with 4 workers).

**Where the review was wrong or imprecise**
- "`prepare_bounds` reads full v1 `pages.bin` into Python+scipy, forcing operators to keep 17.3 GB of v1 files":
  correct before this PR. It now runs on v2. But on ms2 it takes 1.5-2 min with 4 workers, not "15-30 min"
  scaled down; the national time is not measured.
- "Direct-v2 ~69 min → ~18-22 min": no. The v1 prepare itself (29 min) is most of that, and direct-v2 is not
  faster than it (ms2: same CPU, +5.6 % wall). The saving is the conversion step (now parallel anyway) plus 17.3 GB
  of disk.
- "Streaming snap-order... zero extra passes": correct. The cost is 4 bytes per owned edge in the stage 3 spills
  and one small file per tile. It is **opt-in** (`--snap-order`): with the sidecar, ties resolve in the oracle's
  order instead of being flagged, which can move existing measured outputs.
- "`stream.py:542` already computes exact parquet-order `eord`": yes. The monolithic index is simply the batch's
  edge offset plus the edge's rank in its batch (edges are appended in `build_graph` order).

## 16. Tighter exact bounds: highway groups and traffic deltas, from the transit cores (review 2 WP-B)

Review round 2 (Priority 1, WP-B) said the bound graph is too loose. National long trips sweep 1,290 tiles on
average and use 89 % of the CPU; 206 of 100,000 trips hit the 5,000,000-state limit, all rush-hour trips. Two causes:
the national sidecar uses 0.05-degree cells, and bounds are free-flow only. This section adds two tightenings and a
faster `prepare_bounds`. The design and the proof are in [native/tiles.md](../native/tiles.md) ("Tighter bounds").
Every bound is still a lower bound, routes are still optimal, and **every measured route is bit-identical**. The
default `max_states` stays 5,000,000.

**What changed**
- `prepare_bounds` (`benchmarks.multistate bounds`) builds the bound graph from the transit cores
  (`opennav/tiles/bounds_prep.py`). It works on v1 and v2 sidecars, and falls back to the page for a tile without a
  core (none on ms2).
- `--major-cell 0.001`: motorway and trunk ghosts get groups of their own on a 0.001-degree grid, by class.
- Traffic deltas (default on; `--no-traffic` turns them off). Tiles with an affine core store `F(V1) - F(0)` and
  `F(V2) - F(0)` at the weekday AM and PM peaks. A query adds `l1 d1 + l2 d2` for its minute. The format change is
  additive: a router from before this change reads the new `bounds.bin` as a free-flow bound. Checked: 50 long
  trips on the old code with the new sidecar gave identical routes.
- The bound graph code moved out of `transit.rs` into `native/src/bounds.rs`, unchanged apart from the traffic part.

**Setup.** ms2 package and its v2 sidecar, `benchmarks.multistate native`, one process, 200 MB cache, 5M states.
Base: origin code and DLL on `ms2-pages-v2` (0.02 degrees, page-built, free-flow). New: this branch on a copy of it
with `bounds --bounds-cell 0.02 --major-cell 0.001`. Trip sets:
- G7a: 2,400 trips.
- Long PM: 600 long trips, mean 502 km great circle, from `trips --mix 0,0,1 --seed 77`, with departures moved to
  weekday 16:30-18:30.
- Stress: 40 coast-to-coast and island trips (WP-A).

**Contention.** The host is a Windows laptop with 8 cores, shared with other agents' benchmarks. Total CPU load was
99-100 % at the start of every A/B run, so absolute times are contended. Base and new runs were interleaved
(base, new, base, new). Windows reports per-trip CPU in 15.6 ms steps, so p95 and p99 move in those steps.

**Interleaved A/B** (two runs each; tiles, sweeps and states are the same in both runs):

| Trips | Bounds | Tiles mean/p99/max | Sweeps mean/p99 | States mean/p99/max | CPU ms mean (run 1, 2) | p95 / p99 ms |
|---|---|---|---|---|---|---|
| G7a 2,400 | base | 46 / 310 / 501 | 153 / 1,373 | 33,314 / 188,014 / 260,388 | 38.6, 37.3 | 94 / 125-141 |
| | new | 35 / 209 / 365 | 79 / 697 | 25,870 / 117,105 / 208,853 | **34.8, 34.3** (−9 %) | 62 / 94 |
| Long PM 600 | base | 122 / 400 / 588 | 472 / 1,993 | 75,851 / 249,012 / 332,047 | 65.4, 62.9 | 125 / 172 |
| | new | 84 / 238 / 363 | 206 / 963 | 50,700 / 132,234 / 150,034 | **50.7, 52.7** (−19 %) | 94 / 110-125 |
| Stress 40 | base | 248 / 537 / 560 | 826 / 2,032 | 144,446 / 310,310 / 317,078 | 118.0, 112.9 | 191-205 / 234-260 |
| | new | 147 / 234 / 236 | 263 / 786 | 75,897 / 126,666 / 127,292 | **78.5, 80.5** (−31 %) | 126-141 / 169-175 |

- **Output.** Identical in every pair: status, path, cost, distance and duration of every trip. Output SHAs:
  G7a `8f6b3280…`, long PM `8f27b0c8…`, stress `966d05ea…`. No limit errors before or after (2,395 of 2,400 G7a
  trips route; the other 5 fail the same way in both).
- **Bound graph.** 69,075 → 76,343 groups and 2,208,500 → 2,539,292 arcs. 186,025 of the arcs (7.3 %) carry deltas,
  in 370 of 1,667 tiles (the traffic anchors). `bounds.bin` grows from 28.4 to 34.0 MB and `landmarks.bin` from
  4.42 to 4.89 MB. The loaded graph (`bound_memory_bytes`, landmarks included) grows from **23.7 to 28.7 MB**.
- 0.01 + major + traffic on G7a (one run, at the end of the A/B): 33.5 ms, states 21,997 / 76,259 / 96,598,
  48.6 MB, identical output.

**Which tightening does what** (long PM, 600 trips, one run each, not interleaved; load 85-99 %; every run
gave the identical output SHA `8f27b0c8…`):

| Bounds | Loaded MB | Tiles mean/p99/max | Sweeps mean | States mean/p99/max | CPU ms mean/p95/p99 |
|---|---:|---|---:|---|---|
| 0.05, free flow (the national setting today) | 8.6 | 302 / 992 / 1,171 | 1,868 | 177,235 / 592,628 / 680,753 | 107.9 / 235 / 344 |
| 0.05 + major + traffic | 11.8 | 245 / 799 / 1,021 | 1,451 | 145,317 / 470,291 / 593,868 | 96.3 / 219 / 312 |
| 0.03 + major + traffic | 19.5 | 128 / 418 / 575 | 531 | 78,389 / 244,610 / 334,641 | 66.7 / 125 / 172 |
| 0.025 + major + traffic | 23.4 | 108 / 353 / 530 | 377 | 65,782 / 196,557 / 284,564 | 60.9 / 109 / 141 |
| 0.02, free flow (ms2 today) | 23.7 | 122 / 400 / 588 | 472 | 75,851 / 249,012 / 332,047 | 64.9 / 125 / 172 |
| 0.02 + traffic | 25.2 | 108 / 339 / 539 | 371 | 66,702 / 198,498 / 298,138 | 60.1 / 125 / 156 |
| 0.02 + major | 26.9 | 100 / 321 / 470 | 313 | 62,055 / 181,054 / 236,117 | 55.0 / 109 / 141 |
| **0.02 + major + traffic** | **28.7** | **84 / 238 / 363** | **206** | **50,700 / 132,234 / 150,034** | **52.4 / 94 / 125** |
| 0.01, free flow | 41.6 | 92 / 273 / 463 | 257 | 58,559 / 167,723 / 233,015 | 56.8 / 109 / 141 |
| 0.01 + major + traffic | 48.6 | 66 / 152 / 284 | 86 | 38,978 / 78,690 / 97,067 | 48.2 / 78 / 109 |
| 0.005, free flow | 64.1 | 84 / 251 / 335 | 201 | 54,313 / 152,308 / 190,518 | 59.7 / 110 / 141 |
| near-exact free flow (one group per exit profile) | 205.3 | 81 / 247 / 326 | 176 | 52,487 / 149,438 / 183,673 | 88.4 / 188 / 250 |

- Highway groups and traffic deltas work together. At 0.02, traffic alone cuts states by 12 % and highway groups
  alone by 18 %; both together cut them by 33 %. With both, 0.02 beats a near-exact free-flow bound that is
  7x larger. The free-flow bound was the limit, not the cell size.
- One fixed bound for the whole PM window (its weakest minute, valid only for PM trips) gave 52.2k states on
  0.02 + major. The per-minute deltas do better (50.7k), because they price the trip's own minute.
- **Tried and dropped.**
  - Grouping ghosts by their exit-time profile: near-singleton groups, 205 MB, and slower (row above).
  - Splitting cells by the ghost's direction (4 ways): 52.5 MB and *more* states (66k against 62k).
- **Landmarks.** On 0.02 + major + traffic, 4, 8 and 12 landmarks settled 11,750, 10,027 and 9,580 groups per trip.
  CPU was 50.2, 52.4 and 54.0 ms, within noise. States differed by under 0.04 %, through the exit bound that
  landmarks loosen (tiles.md). The table costs 2.4, 4.9 and 7.3 MB. 12 landmarks did not help, so the count stays
  8 and the seeding is unchanged.
- **`prepare_bounds` time.** 16-37 s on ms2 with 4 workers, depending on the cells (0.02 + major + traffic: 19.9 s).
  It reads 68 MB of core chunks and the package tiles' ghost columns, and no pages. For comparison, section 15
  measured 116 s for the page-based rebuild on v2 (93 s on v1), with the same workers on the same host but at a
  different time. The output is byte-identical for 1 and 2 workers, and for a v1 sidecar and its v2 conversion
  (tested).

**Ties.** No change to tie-breaking was needed. Equal-cost routes are still resolved by the first found label
(strict `<`), and tile order depends on the bound, so a tighter bound could in principle pick the other of two
exactly equal routes. That did not happen in any measured run: 15 bound variants on 600 long trips, two G7a and two
stress pairs, and 0.01 on G7a. The parity tests (`test_native_tiles`, `test_native_wp1`, `test_native_wpa`,
`test_native_compact`, and the new `test_native_bounds` against the oracle) pass.

**Where the review was wrong or imprecise**
- "`f` is concave on R²": only where the weights are affine, which is the traffic hull of a tile with a core. The
  `[0.8, 4]` factor clamp and the `1e-6` weight floor make `f` non-concave elsewhere. So `V1` and `V2` must be hull
  points (they are real peak minutes), and tiles without a core get no deltas.
- "Enclose all traffic points in the triangle": not quite. With the shipped parameters, 961 of the 2,880 weekday
  and weekend minutes lie outside the triangle `0, AM peak, PM peak`. They miss only by about 1e-10: off-peak
  minutes sit on the line through 0 and the AM peak, and the AM vertex is a hair below that line. A barycentric
  weight would still be negative, and other parameters could move points further out. So those points need a
  second argument: monotonicity along the cone `alpha >= dir_weight |beta|`. That holds for a core if every arc has
  `|cb| <= dir_weight ca`, which preparation checks per tile.
- "Removing 1-3 h of PM-peak slack": overstated. Traffic touches only urban motorway and trunk edges near
  anchors (factor up to about 1.8 outbound at PM peak). On its own it cuts states by 12 % at 0.02.
- "Highway groups for `cls <= PRIMARY`, adaptive cells of ~30-35 groups per tile": motorway and trunk only was
  measured (−18 % states at 0.02). Adaptive per-tile cells were not built. A uniform finer cell already shows
  the trade-off in the table, and memory is the binding constraint.
- "12 landmarks from a central seed": 12 settled 4.5 % fewer groups but was not faster (above).
- "3-4x fewer tiles, states, −45-60 % CPU": against 0.05 free flow on ms2 long PM, 0.02 + major + traffic gives 3.6x
  fewer tiles, 3.5x fewer states and −51 % CPU (one contended run each). The memory cost is 3.3x (8.6 → 28.7 MB).
  Against the 0.02 bounds ms2 already had, the gain is −31 % tiles, −33 % states and −19 % CPU (interleaved).
- "Deltas ~6-15 MB nationally": about right. On ms2 they cost 1.5 MB, plus 1 byte per group and 4 bytes per row.
- "Zero parity risk": correct as measured (above), with the residual equal-cost tie caveat.

**National (*estimate*, not measured: this host has no national package).**
- **Size.** Scaled by the ratio of 0.05-degree group counts (national 228,559 against ms2 31,152, 7.3x):
  - 0.02 + major + traffic: about 560k groups, 18.5M arcs, **~185-210 MB loaded** and a ~250 MB `bounds.bin`.
  - 0.03 + major + traffic: ~140 MB loaded.
  - 0.05 free flow (today): ~63 MB loaded.
- **Cache budget.** The bound graph is charged to the router's page budget (`--cache-bytes`), and is skipped if
  `bounds.bin` is larger than the budget. So `--cache-bytes` must grow by the bound size: about 400 MB for one
  shared cache in thread mode, which holds the graph once. Process mode holds two copies (~420 MB). If that does
  not fit 1 GB, use 0.03 + major + traffic, which on ms2 still has 2.3x fewer states than 0.05 free flow.
- **Command.** Section 9, step 2c. It rewrites `bounds.bin`, `landmarks.bin` and the index of `us-pages-v2` in
  place (it unlinks first, so hard links to v1 files are safe), with no router open. Time: about 2-5 min with
  14 workers.
- **Effect.** On ms2, long PM trips went from 0.05 free flow to 0.02 + major + traffic with −72 % tiles, −71 %
  states, −78 % maximum states and −51 % CPU. National long trips are about 3x longer (1,659 km mean), so the coarse
  bound costs them at least as much. If their CPU falls by 40-55 % and they stay 89 % of the total, the national
  mean CPU per trip falls by about **35-50 %**. The 206 limit trips routed under 20M states. A 3.5-4.5x cut in the
  tail (ms2: p99 −4.5x, max −4.5x) would bring most or all of them under 5M. Both figures need the national run to
  confirm.

**Not done.** Directed giant-SCC flags in `components.bin` (optional in the brief). The weak components already
reject `island_in` and `island_out` trips before search (section 12). A directed flag would only add an early exit
for one-way traps. It is exact only if computed on the search graph's directed links, and was not needed for any
measured gain here.

## 17. OD schedule and eviction order for the national mix (WP-E, review round 2 priority 7)

Review round 2 (`neon-review-2.md`, priority 7 and the eviction item of priority 4) proposed three changes:
supercells scaled with the package (`max(32, n_tiles // 96)`) or long and short trips in two separately sorted
streams; a superlinear trip weight (`1 + (km / 200) ** 1.35`); and a segmented eviction order with a protected quota
for hot decoded pages. All three were treated as hypotheses. **Result:** supercells are now 256 tiles by default
(0.7-7 % fewer bytes in every run but one, which read 0.8 % more: the densest trip set at a tight budget); the trip
weight is unchanged; a `segmented` eviction order is added but stays opt-in, because it reads 14 % more on Atlanta
G6 in process mode. Outputs are bitwise identical in every run below (SHA-256 per trip set: multi-state 2,400
trips `67110db2...`, 12,000 trips `61c703c8...`, Atlanta G6 `46f239fd...`, Atlanta 2,000 trips `d7c5ead8...`).

**Trip sets.** `g7a-trips.csv` (2,400 trips: 35 % local, 35 % regional, 30 % long, the national shares; long
trips here average 510 km, against about 1,660 km in the national mix) and a denser set with the same mix,
`python -m benchmarks.multistate trips ms2-pkg dense-12k.csv --n 12000 --pool 200000 --seed 52`: 7.2 trips per
tile, close to the national 8.4 (100,000 trips on 11,848 tiles). Sidecar `wp22/pages-v2s` (section 13). Native
library and code at `bdade40` (#131), before WP-A (#133), WP-D (#132) and WP-B (#137): the A/B differences are
schedule and eviction effects, but the absolute figures predate those changes.

### How the options were screened

A recorder (`opennav-data/wpe/tools/trace.py`) logged every page-cache access of every trip (decoded page, core,
detail and unpack block, with its size) on one router. Routes do not depend on the cache, so the access lists
can be replayed (`sim.py`) under any order, eviction policy and budget, with two workers taking pieces from the real
`BlockScheduler` and each other's live pages pinned. The replay leaves out query-local bytes. It matched the
measured runs at a 300 MB cache (page MB/trip, replay vs measured: pages-first 1.064 vs 1.067, lru 0.851 vs 0.86,
256-tile supercells 1.031 vs 1.037, segmented 0.966 vs 0.968). **It was wrong at a tight budget**: there, live
queries take much of the budget, and segmented read 29 % *more* than pages-first in the measurement, while the
replay predicted 4-7 % less. Everything below is measured unless it says *replay*.

### Supercells (`super_tiles`)

The review's formula gives 32 on both packages measured here (1,667 and 64 tiles), so it would change nothing. In
the replay the best size was not a share of the package. On the multi-state package with pages-first, bytes fell
steadily from 32 to 256 tiles at every budget from 30 to 250 MB (−3 to −13 %). On the 64-tile Atlanta package,
32 tiles (two supercells) was the worst choice for G6, and one supercell was the best. A supercell should be wider
than a regional trip, so that the trips into one destination tile from all around it run together; tiles hold
about the same number of edges everywhere, so that is a tile count. 256 tiles is about 300 km across on the
multi-state package. `DEFAULT_SUPER_TILES = 256`; `OPENNAV_SUPER_TILES=N` overrides it.

Measured, default eviction order (pages-first); page MB/trip = page-cache reads (pages, details, transit) over all
trips. Package-tile reads by the 1-in-1,000 path check are left out: which trips the check samples depends on the
order (one sampled long trip reads about 100 MB of tiles).

| Run | 32 tiles (before) | 256 tiles | Change |
|---|---:|---:|---:|
| Multi-state, 2,400 trips, threads, one 300 MB cache (2 runs each) | 1.067 / 1.067 | 1.037 / 1.035 | −3.0 % |
| Multi-state, 2,400 trips, threads, one 75 MB cache (2 runs each) | 2.372 / 2.386 | 2.356 / 2.369 | −0.7 % |
| Multi-state, 12,000 trips, threads, one 75 MB cache (3 pairs) | 1.910 / 1.894 / 1.902 | 1.907 / 1.926 / 1.919 | **+0.8 %** |
| Atlanta G6, threads, Linux cgroup (4 runs vs 6) | 185.4-187.6 MB | 172.5-173.9 MB | −7.2 % |
| Atlanta G6, processes, Linux cgroup (4 runs vs 6) | 247.4-250.1 MB | 237.9-238.6 MB | −4.2 % |
| Atlanta, 2,000 trips, threads, Linux cgroup (4 runs vs 8) | 2,066.7-2,069.1 MB | 1,973.3-1,995.9 MB | −4.1 % |

- The Atlanta rows are totals for the run (100 or 2,000 trips), from CI runs 50243508002 and 50246824884
  (`gh workflow run measure.yml` on this branch with a temporary A/B step; that step is not merged).
- The gain shrinks as the budget tightens. At 75 MB (a 26 MB page budget after the fixed deductions, and live
  queries take part of that) it is within ±1 %, and on the 12,000-trip set 256 tiles read 0.8 % *more*. That set
  at that budget is the closest to the national run here (7.2 trips per tile; a national page budget is about 2 %
  of the sidecar). Expect no more than ±1 % nationally (*estimate*), not the review's −5 to −12 %. The national
  run can check it with a 2,000-trip A/B: `OPENNAV_SUPER_TILES=32` against the default.
- Splitting long and short trips into two sorted streams (fine supercells for short, coarse for long, interleaved
  per coarse cell) read 1-5 % *more* than one stream in the replay, at every budget. It was not implemented.
- Time: on this shared laptop, wall and CPU varied by up to ±25 % between identical runs (host load 6-100 %
  before a run, 87-89 % on average during the last 12,000-trip pair), so no time difference is claimed. On the
  12,000-trip set, process CPU for 256 against 32 tiles was +7.5 %, +7.7 % and −6.5 % in the three pairs. On
  Linux CI run 50243508002, G6 thread-mode wall was 0.78-0.80 s against 0.85-0.86 s for 32 tiles, and the
  2,000-trip runs were level. Peak memory was unchanged.

### Trip weight

Measured per-trip CPU, one thread, input order, 300 MB cache (`benchmarks.multistate native`):

| km | 0-10 | 10-25 | 25-50 | 50-100 | 100-150 | 150-250 | 250-400 | 400-600 | 600-800 | 800-1,300 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| CPU ms, 2,400 trips | 17.1 | 20.3 | 23.4 | 26.0 | 28.1 | 30.8 | 43.4 | 56.4 | 73.3 | 92.9 |
| CPU ms, 12,000 trips | 15.7 | 18.6 | 21.6 | 23.1 | 25.6 | 31.1 | 39.1 | 50.2 | 66.7 | 88.8 |

- Least squares: 18.5 + 0.078 km and 16.7 + 0.072 km, so a weight of 1 + km / 230; the best power fit has an
  exponent of 1.10-1.15. The current `1 + km / 200` is within 15 % of that. The review's `1 + (km / 200) ** 1.35`
  fits worse: it weighs a 500 km trip at 4.4 local trips against 2.9 measured.
- The national figure the review cites (Run B, old kernel and 0.05° bounds; the per-trip file is not on this
  laptop) is a long trip about 26 times a local one by its own class means (490 vs 18.7 CPU ms), not 60 times.
  That is steeper than the multi-state package (2.9 times), and it should change with WP-B's tighter bounds. No
  fixed formula fits both.
- **The weight does not matter for balance.** It only places block cuts and caps piece sizes; workers steal
  blocks and the last pieces are small. Simulated on 100,000 trips with a national-shaped cost (top 10 % of trips
  = 73 % of CPU; current weight, the review's weight, the true cost, or weight 1 for every trip; shuffled, sorted
  or clustered orders): makespan/mean 1.0000-1.0003 in every case (*simulation*). Measured `cpu_max_over_mean` was
  1.002-1.048 on this host, mostly from host contention. The weight was left as it is.

### Eviction order

`OPENNAV_PAGE_EVICTION=segmented` (new, opt-in): a transit entry (core, unpack or detail block) used again after
its admission moves to a protected segment holding at most 80 % of what the cache may hold at that moment (the
budget minus live queries' bytes); the least recently used of the unpinned decoded pages and the unprotected
transit entries goes first, the protected entries last. Decoded pages are never protected.

The review's design (protect a quota of recent decoded pages, LRU for the rest) behaved like `lru` in the replay
under the OD schedule, and read 4-18 % more than pages-first in input order (quota 10-30 % of the budget).
Protecting the reused transit entries instead kept most of `lru`'s gain under OD and lost little elsewhere in the
replay, so that is the variant implemented. Measured (page MB/trip; Atlanta: MB per run):

| Run | pages-first | lru | segmented |
|---|---:|---:|---:|
| Multi-state, 2,400 trips, 300 MB, 32 tiles | 1.067 | – | **0.888** (−17 %) |
| Multi-state, 2,400 trips, 300 MB, 256 tiles | 1.036 | 0.933 (−10 %) | 0.964 (−7 %) |
| Multi-state, 2,400 trips, 75 MB, 256 tiles | 2.362 | 2.449 (+4 %) | 2.369 (+0.3 %) |
| Multi-state, 12,000 trips, 75 MB, 256 tiles | 1.917 (3 runs) | – | 1.854 (−3 %) |
| Atlanta G6, threads, 256 tiles | 172.5-173.9 | 186.1-187.7 (+8 %) | 174.7-176.8 (+1.5 %) |
| Atlanta G6, processes, 256 tiles | 237.9-238.6 | 313.1-314.0 (+32 %) | 270.7-272.1 (**+14 %**) |
| Atlanta, 2,000 trips, threads, 256 tiles | 1,975-1,996 | – | 1,967-1,979 (−0.6 %) |

- Not better everywhere, so it is **not the default**. It loses most where each process has a small cache of its
  own (G6 processes, 32 MB each). Before its protected share was tied to what the cache may hold at the moment
  (first version: 80 % of the whole budget), it read 29 % more than pages-first at the 75 MB multi-state budget
  (3.05 against 2.36 MB/trip). The Atlanta rows include both versions (CI run 50243508002 ran the first,
  50246824884 the second); they read within 1 % of each other there.
- For the national run, `segmented` is worth an A/B on a 2,000-trip sample in thread mode, where it was within
  +1.5 % or better in every measurement here. `lru` is not: it read more at the tight multi-state budget.

### Atlanta again, on the current code (v2 sidecars in CI, WP-A, WP-B and WP-D merged)

CI run 50254629097 (branch `perf/wp-e-ab`: this PR rebased on `28e06c4` plus the temporary A/B step). Page-cache
MB per run; outputs identical within each trip set (`575e8e8d...` for G6, `066dc389...` for 2,000 trips).

| Run | 32 tiles, pages-first | 256 tiles, pages-first | 256 tiles, segmented | 256 tiles, lru |
|---|---:|---:|---:|---:|
| G6, threads | 121.1 / 121.1 | 109.9 (3 runs) (−9.2 %) | 106.6 / 105.2 (−3.6 %) | 105.4 (−4.1 %) |
| G6, processes | 156.8 / 156.9 | 149.6-149.8 (−4.5 %) | 152.3 / 152.5 (**+1.8 %**) | 155.9 (+4.1 %) |
| 2,000 trips, threads | 1,571.7 / 1,567.3 | 1,511.9 / 1,524.2 (−3.3 %) | 1,360.1 / 1,350.2 (−10.7 %) | – |

With v2 sidecars and the tighter bounds, `segmented` reads less than pages-first in thread mode on Atlanta too,
but still more in process mode (+1.8 %), so it stays opt-in. The 256-tile default holds on the current code.

## 18. Native chunk I/O, v3 search cores, one snap LRU, honest logical reads (review 2 WP-C)

Review 2 (`neon-review-2.md`, priority 4 and priority 3 item 4) proposed these changes from reading the code.
Each claim was checked and the changes measured; where the review was wrong, it says so. Design and format:
native/tiles.md, "Native chunk store and format v3 search cores".

**Routes are unchanged.** Every run below has the same output SHA-256 as the base (`69e0a29`, #133):
- 2,400 G7a trips, 9 interleaved Job Object runs, base on v2 against new on v2 and on v3: `29794a1c…` (CSV
  `ee937b30…`).
- 600 trips at 1 worker, 2 processes, 2 and 3 threads on one cache, and 40 MB budgets that evict all the time:
  all `d5e6db79…`.
- Linux CI (run 50252084277): G6 `575e8e8d…`, the same as #133, in every variant including v3 in processes
  and threads; 2,000 trips `066dc389…` in every mode and format.

The measurements below were taken before WP-D (#132), WP-B (#137) and WP-E (#138) merged. After rebasing onto
all three, the 600-trip check still gives `d5e6db79…`:
- Python readers, 1 worker; chunk store, 2 processes;
- v3 cores, 3 threads, 40 MB;
- `OPENNAV_PAGE_EVICTION=segmented` (Python readers);
- v3 with `lru`, 2 threads. `prepare_bounds` (now WP-B's `bounds_prep`) also reads v3 cores; the bound graph it builds equals the
one built from v2, byte for byte (`test_prepare_bounds_on_a_v3_sidecar`).

| Change | Code | Measured here | Review's claim |
|---|---|---|---|
| Native checked chunk store: cores, unpack and detail blocks read, checked, parsed and cached in Rust; one call per run of core tiles and per path unpack | `chunks.rs`, `native_pages.py` (`NativeChunks`), `native.py` | GIL held 8.8-9.1 → **4.3-4.9 ms/trip** (−48 to −51 %); CPU −1.4 ms/trip (v2) | −6 to −9 ms/trip CPU; GIL share < 10 % |
| v3 search cores: binary header, u32 offsets, u16 ids, relative block directory | `compact.py` (`encode_core_v3`, `upgrade_sidecar`, `core_format=3`) | cores 67.9 → **53.5 MB (−21 %)**; transit.bin bytes/trip −9 %; CPU −3.0 ms/trip with the store | ~30 % smaller; bytes/trip −15 to −25 % |
| One snap LRU for the thread routers on one cache | `snap.rs` (`opennav_snap_v2_open_shared`), `snap_pages.py`, `native.py` | `snap_index` line at 2 threads 16.4 → **8.2 MB**; the 8 MB goes to the page cache | right (8 MB per thread router) |
| Native reads in the logical read counters | `fileio.count_reads`, `QueryPages.flush_io`, `NativeSnapPages._flush_io` | snap.bin: **81 KB/trip** that `file_io_routing` did not count before | right |
| Index lists as arrays, shared by thread routers, counted once | `native_pages.py` (`EntryTable`, `TransitTable`), `ledger.py` | **1.68 → 0.27 MB** per router (1,667 tiles); thread routers add 0 | right in kind (~14 MB nationally) |

### Where the GIL time was (single thread, `benchmarks.multistate gil`, 1,000 trips after 200 warm)

Before this change, a per-function breakdown of the 8.9 ms/trip held:
- **The unpack path, 4.5 ms:** compact unpack glue 1.68 ms, the rest of `_unpack_v2` 1.67 ms, unpack block reads
  0.62 ms, detail blocks 0.56 ms.
- Search core misses: 0.77 ms.
- The rest: reweighting 0.54 ms, snapping 0.48 ms, cache trimming 0.40 ms, page loads 0.36 ms.

**The review was wrong about the main cost.** It named core misses ("every core miss currently runs Python
`BoundedReader.read` → `sha256_bytes` → `json.loads`…"). The unpack path cost about six times as much. This PR
therefore moves both into Rust: path expansion is one `opennav_chunks_unpack_v1` call over all of a path's core
steps, and missing cores load inside the sweep.

| `gil`, 2 interleaved runs each | GIL held ms/trip | GIL share | wall s | native calls / 1,000 trips |
|---|---:|---:|---:|---:|
| base (v2) | 9.10, 8.83 | 29.5 %, 29.0 % | 30.9, 30.5 | 19,272 |
| new, v2 | 4.57, 4.95 | 17.6 %, 17.9 % | 26.0, 27.7 | 60,480 |
| new, v3 | **4.32, 4.73** | 17.3 %, 18.4 % | 25.0, 25.7 | 60,415 |

The 10 % target is not reached. What still holds the GIL: snapping glue, page and endpoint bookkeeping (full
pages are still Python's), route assembly, and about 40 small calls per trip that publish the cache state to the
store (cheap, but each is a ctypes round trip). An atomic counter the store reads directly would remove most of
those calls (*not done*).

### Two threads, one cache (`benchmarks.multistate threads --threads 1 2 --shared-cache`, 1,200 trips, 150 MB per thread)

| 2 interleaved runs each | 1 thread wall / CPU s | 2 threads wall / CPU s | pages + transit MB/trip (2 threads) |
|---|---|---|---:|
| base (v2) | 38.4 / 37.6; 34.6 / 34.4 | 23.8 / 35.3; 18.4 / 31.9 | 1.303 |
| new, v2 | 33.1 / 32.5; 32.8 / 32.2 | 20.6 / 32.4; 15.9 / 29.3 | 1.297 |
| new, v3 | 36.6 / 33.7; 32.7 / 32.1 | **16.4 / 30.5; 15.8 / 29.5** | **1.270** |

The host ran other agents at 75-99 % CPU throughout, so walls vary by up to 30 % between runs. Some 2-thread
speed-ups come out above 2x because the 1-thread run had the worse share of the host. Two-thread wall time,
mean of 2 runs: base 21.1 s, new v2 18.2 s (−14 %), new v3 16.1 s (−24 %). All runs are identical to their
1-thread run.

### Windows Job Object (2 CPUs, 1 GB, 2,400 G7a trips, 2 threads, one shared 300 MB cache; 3 interleaved runs each)

| | peak job commit | ledger steady | CPU ms/trip | route wall s | logical MB/trip (all files) | pages + transit MB/trip |
|---|---:|---:|---:|---:|---:|---:|
| base (v2) | 473.2-473.7 MB | −0.10 to −0.11 | 32.0, 30.3, 29.6 | 78.9, 86.4, 69.1 | 1.113 | 1.059 |
| new, v2 | 467.4-469.9 MB | −0.05 to −0.08 | 29.5, 30.2, 28.0 | 68.9, 68.0, 62.6 | 1.185-1.189 | 1.050-1.053 |
| new, v3 | 475.5-477.8 MB | −0.05 to −0.08 | **26.7, 28.6, 27.6** | 75.7, 60.9, 62.3 | 1.166-1.171 | **1.031-1.035** |

- **CPU per trip:** −4.5 % on v2 and **−9.8 % on v3** (means 30.6 → 29.2 → 27.6 ms), on a host at 83-99 %
  load, so treat the size as approximate.
- **Peak is level, by design.** The 8 MB of snap budget that the second thread router no longer needs goes back
  to the page cache: page budget 260.3 → 268.3 MB, cached pages 258.0 → 265.0 MB. The ledger steady comparison
  moves from −0.10 to about −0.06.
- **Logical bytes rise 6.5 % only because snap.bin is now counted** (81.2 KB/trip; it was missing before).
  Without it: 1,113 → 1,107 (v2) → 1,091 KB/trip (v3, −2.0 %). By file, v3 against base: transit.bin 112.3 →
  102.3 KB/trip (−8.9 %), pages.bin 757.0 → 747.2, details.bin 189.3 → 185.4.

### Linux CI: Atlanta, qualifying cgroup (`measure-atlanta` on #136, run 50252084277)

| | `memory.peak` | ledger steady | CPU ms/trip | bytes/trip (physical) | G8 ratio |
|---|---:|---:|---:|---:|---:|
| G6 processes, v2 (3 gate runs) | 131.8-132.2 MB | −0.094 to −0.095 | 12.18, 12.57, 12.14 | 1.83-1.84 MB | 0.430-0.432 |
| G6 processes, **v3** | 129.3 MB | −0.075 | 11.39 | 1.80 MB | 0.422 |
| G6 threads, v2 (3 gate runs) | 106.8-108.3 MB | −0.075 to −0.085 | 12.32, 11.97, 12.46 | 1.30-1.31 MB | 0.304-0.308 |
| G6 threads, **v3** | 107.7 MB | −0.079 | 11.74 | 1.28 MB | 0.299 |
| 2,000 trips, threads, mmap pinned, v2 | 140.4 / 119.7 MB | −0.118 / −0.122 | 10.48 / 10.57 | 835 / 820 KB | 0.196 / 0.192 |
| 2,000 trips, threads, mmap pinned, **v3** | 119.4 / 120.6 MB | −0.112 / −0.125 | 10.41 / 10.45 | 812 / 811 KB | 0.190 |

- **All six G6 gate runs pass.** Each mode is level with or slightly better than its v2 runs on the same runner.
- **The rebased head** (run 50255766428, after WP-B) gives the same SHA-256 values, and every gate passes again:
  - G6 peaks: processes 129.9-131.5 MB (v3 130.2), threads 107.6-108.6 MB (v3 108.1).
  - 2,000-trip peaks: 137.2 / 120.2 MB (v2) and 137.6 / 140.0 MB (v3).
  - The 2,000-trip peak moves between about 120 and 140 MB from run to run in both formats, so **no peak
    difference between v2 and v3 is claimed**.
- **Against the run that merged WP-A** (50245301357; a different runner, so a rough comparison only):
  - G6 thread mode now peaks at 106.8-108.3 MB (was 100.8-101.7 MB) and reads 1.30 MB/trip (was 1.44 MB/trip).
    The thread router's 8 MB snap budget now buys pages, as intended.
  - Processes are unchanged at 1.83 MB/trip, since each process has one router.
- **physical/logical** is now 1.07-1.09 in every run, because native snap.bin reads are counted.
- **Ledger:** the 2,000-trip runs with the glibc defaults still fail the steady rule (−0.21 / −0.22), as before
  this change. The review expected native I/O to fix the "glibc arena bloat" from short-lived `bytes` objects.
  **It does not** (or not measurably). The mmap pin (or WP-A's `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500`) is
  still needed.

### National effect (*estimate*, not measured: no national package on this host)

- **Cores.** Scaling −21 % from ms2 to the 11,848 national tiles: the review's ~370 MB of static v2 cores would
  be about 290 MB in v3, not 260 MB.
- **Index.** About 1 KB per tile becomes 161 B: 12 MB → 1.9 MB per process, shared by its threads.
- **CPU.** Per-trip CPU falls by the measured 5-10 % above, mostly in the GIL-held part, so the two-thread
  ceiling rises. National long trips spend most of their time in the kernel's sweeps (review: 89 % of CPU in
  long trips), which this change does not touch, so the national saving is probably nearer the low end.

### Where the review was wrong or imprecise
- **"Every core miss… holding the GIL" as the main glue cost:** no. Core misses were 0.77 of 8.9 ms held; the
  unpack path was 4.5 ms (see above).
- **"−6 to −9 ms/trip CPU":** −1.4 ms (v2) and −3.0 ms (v3) measured here. The GIL-held time fell by 4.3 ms,
  but part of that work now runs, GIL-free, in Rust.
- **"~30 % smaller cores" and "−15 to −25 % bytes/trip":** −21 % core bytes. Bytes/trip: −9 % transit.bin and −2
  to −3 % pages + transit. Cores are a small share of the bytes a trip reads; pages and details dominate.
- **"GIL-held share < 10 %":** 17-18 % (from 29 %).
- **"Native I/O removes glibc arena bloat":** not measurably (Linux ledger results above).
- **Shared snap LRU, index lists as arrays, uncounted snap reads:** right, as measured above.

### Defaults

- **The chunk store is on by default** for compact sidecars (`OPENNAV_NATIVE_CHUNKS=0` restores the Python
  readers).
- **v2 stays the default format of every writer**, and v2 sidecars stay readable.
- **`OPENNAV_PAGE_EVICTION=segmented`** (WP-E, section 17, opt-in) is not implemented by the store. With it,
  v2 sidecars use the Python readers, as before this change, and v3 sidecars refuse to open.
- **v3 is opt-in:**
  - New sidecars: `prepare_pages(compact_pages=3)` or `benchmarks.multistate prepare --compact --core-format 3`.
  - From v1: `convert_sidecar(core_format=3)` or `compact --core-format 3`.
  - From an existing v2 sidecar: `compact.upgrade_sidecar(store, v2, v3)`, which rewrites only transit.bin (3.6 s
    on ms2) and hard-links the rest.
- **Recommendation for the national run:** upgrade the national v2 sidecar to v3 and confirm on the 2,000-trip
  sample that outputs are identical, before the G9 run.

## 19. Step 8 final gate table (round 2 merged)

All five round-2 work packages are merged (#133 WP-A, #132 WP-D, #137 WP-B, #138 WP-E, #136 WP-C). This section
measures the five-state package once more, gate by gate, on the merged code. It uses the sidecar and run mode that
step 9 should use. Each number is labelled:

- **measured:** a measurement on this host or in Linux CI;
- **proxy:** a Windows Job Object figure, which never qualifies for a memory gate (design 8.2, R9);
- **estimate** or **extrapolation:** not measured.

**Code.** `de32cda` (the merged head). This PR changes only benchmark harnesses and adds tests (listed at the end).
No routing code changed. The native library was built from `de32cda` and frozen for every run.

**Host.**
- The same Windows 11 laptop as before: AMD Ryzen 5 7235HS (8 logical CPUs), 16.8 GB RAM, Micron NVMe.
- No other agent was benchmarking. Desktop apps (a browser, sync clients) kept the idle CPU load at 4-43 %, sampled
  before each run. That is far quieter than sections 11-18 (50-100 %), so **compare CPU figures within this
  section, not with earlier sections**.
- Free RAM was 4-5 GB during the timed runs, because two idle `opennav serve` processes and the apps held the rest.

**Data.** `ms2-pkg`: 1,667 tiles, 24,998,416 edges, built at `2fa4c39`. Trip sets:
- `g7a-trips.csv`: 2,400 trips, 35 % local, 35 % regional, 30 % long;
- `long-pm.csv` (WP-B): 600 long trips at the PM peak;
- `dense-12k.csv` (WP-E): 12,000 trips, 7.2 per tile, close to the national density.

### The recommended sidecar (task 1)

The sidecar has v3 search cores (WP-C) and WP-B bounds (0.02-degree cells, motorway and trunk groups on a
0.001-degree grid, traffic deltas). It also has 8 landmarks, `components.bin` and snap.bin v2. It was made in two
ways, and both give the same bytes:

```
# a. direct compact (v2) preparation, WP-B bounds in place, then the v3 upgrade (3.1 s)
python -m benchmarks.multistate prepare ms2-pkg pages-v2 --compact --workers 6 --bounds-cell 0.02 \
  --max-tiles 100000 --max-ghosts 5000000 --max-groups 1000000 --max-arcs 60000000      # 630 s
python -m benchmarks.multistate bounds ms2-pkg pages-v2 --bounds-cell 0.02 --major-cell 0.001 --workers 6 \
  --max-tiles 100000 --max-ghosts 5000000 --max-groups 1000000 --max-arcs 60000000      # 20 s
python -c "...compact.upgrade_sidecar(TileStore('ms2-pkg'), 'pages-v2', 'pages-v3')"     # 3.1 s
# b. direct v3 preparation, then the same bounds command
python -m benchmarks.multistate prepare ms2-pkg pages-v3d --compact --core-format 3 --workers 6 --bounds-cell 0.02 ...  # 559 s
```

| | Measured |
|---|---|
| direct v2 prepare, 6 workers | 630 s wall, 2,651 CPU-s, peak process-tree RSS 1,031 MB (291 MB private per process at most) |
| direct v3 prepare, 6 workers | 559 s wall, 2,505 CPU-s, 1,035 MB |
| WP-B bounds rebuild, 6 workers | 14-20 s, 46-50 CPU-s, 535 MB |
| a. vs b. | **all 8 files byte-identical**, index included (SHA-256) |
| against earlier sidecars | pages, details and v2 transit equal `ms2-pages-v2`; snap.bin v2 and components equal `wp22/pages-v2s`; bounds and landmarks equal WP-B's `nb-02-m001-t` |
| v3 sidecar files | snap.bin 1,938,754,696; pages 729,034,721; details 399,974,656; transit 746,692,256 (v2: 761,100,876); bounds 34,000,856; landmarks 4,886,336; components 333,472; index 594,293. **Total 3,854,271,286 B (0.62x the package)** |
| bound graph | 76,343 groups, 2,539,292 arcs (186,025 with traffic deltas, in 370 tiles); 28.7 MB loaded with landmarks |

**v2 and v3 give the same routes.** `benchmarks.multistate compare` checked 2,395 G7a trips (in 3 pairings) and
596 long-PM trips. All were identical: path, cost, distance, duration, snaps and `states`, with ETA deviation 0.
The same 5 G7a trips and 4 long-PM trips fail in both. Every Job Object run also wrote the same output.
- Output SHA-256 `29794a1c…`, CSV `ee937b30…`: 3 runs on v3 with 2 threads, 2 processes, 1 worker, and v2 with
  2 threads.
- This is the same output as WP-C's runs (section 18). Routes have not changed since #133.

### Gate table

| Gate | Pass condition (design 12) | Result on step 8 | Kind | Verdict |
|---|---|---|---|---|
| **G2** build parity | P1 0 differences; shuffled parquet → byte-identical tiles | CI on every PR (`tests/test_stream_build.py`: `test_the_oracle_is_byte_identical_under_shuffles_and_equals_the_stream`, `test_canonical_order_is_byte_identical_under_shuffles`); Atlanta graph build 2 shuffles 64/64 and P1 0 ([tile-gates.md](tile-gates.md)); P1 re-run below; the five-state package rebuilt at `de32cda`: all 1,667 tiles and the manifest **byte-identical** to `ms2-pkg` (built at `2fa4c39`; task 3) | measured | **pass** |
| **G3** correctness | fixture green; P2 100 %; P3 100 %; P4 100 % excluding listed ties | fixture in CI (`de32cda`: 1,294 passed, 136 skipped, Python 3.12 with the native library required); Atlanta graph build 2 at 16/64/256 tiles: P2 4,999 + 1 exact tie per cut, P3 100 % (exact ties listed), P4 20,000/20,000 per cut with 0 ties (below); multi-state P4 with snap-order 41,184/41,184 identical (task 3) | measured | **pass** (exact ties listed) |
| **G4** shortcut validity | negative tests rejected; 0 unpacked edges disallowed in 10,000 routes | negative tests in CI (`tests/test_tile_gates.py:94-172`); Atlanta graph build 2: 12,036 routes per cut, 0 disallowed at 16, 64 and 256 tiles; multi-state: 14,323 routes (2,400 G7a + 12,000 dense trips), 5,326,109 edges and 5,311,786 turns, **0 disallowed** | measured | **pass** |
| **G5** determinism | P6 bitwise equal | multi-state: 1 worker, 2 processes and 2 threads on one cache give one output (`29794a1c…`) on 2,400 trips; v2 = v3. Atlanta graph build 2 P6: 10,000 trips x 9 configurations, one digest (`eee9b8e8…`), 0 differing trips | measured | **pass** |
| **G6** memory (proxy) | Atlanta 64 tiles, 2 workers: cgroup `memory.peak` ≤ 350 MB, oom 0, ledger within 15 % | **Linux cgroup (qualifying):** Atlanta peaks 106.4-131.5 MB in every mode, oom 0 (runs 50255766428, 50263291678 and 50280928647, details below). Windows Job Object on the multi-state package: 475-477 MB peak (threads), 565 MB (processes); ledger −0.13 to −0.17 | measured (Linux); proxy (Windows) | **pass** (Linux); Windows not a gate result |
| **G7a** mean CPU | ≤ 50 ms/trip, ≥ 15 M edges | **19.9-23.6 ms** (1 process, 4 runs); 19.5-22.1 ms per thread (2 threads, 3 runs) | measured | **pass** |
| **G7a** p99 latency | ≤ 500 ms | **63-76 ms** (1 process); 71-81 ms (2 threads) | measured | **pass** |
| **G7a** cold start | ≤ 30 s | **0.93-0.97 s** process start to router ready (startup files cached); **1.70 s** with the startup files uncached, on a host at 100 % load | measured | **pass** |
| **G7a** time-key deviation | ≤ 0.5 % at p99 | **0**: the kernel serves every minute exactly (no stored keys); v2 = v3 bit for bit | measured | **pass** |
| **G7b** overlay budget | bytes and hours at scale, extrapolated, fit the operator's disk and time | 3.85 GB sidecar (0.79 GB overlay); 559 s + 14 s on 6 workers. National *extrapolation*: ~24 GB sidecar, ~5 GB overlay, ~20-30 min on 14 workers | measured + extrapolation | **pass** (fits 140 GB / 16 cores) |
| **G8** I/O | bytes/trip × 27.8 trips/s ≤ 0.5 × sustained random read | **1.19 MB/trip** logical (path check included) × 27.8 = **33.1 MB/s** against 0.5 × 143.7 = 71.9 MB/s: ratio **0.46**; 0.52 against the slowest reading | measured (logical, an upper bound on physical) | **pass** |

### G7a in detail

Single process (`benchmarks.multistate native`, 200 MB cache, `max_states` 5,000,000, the router default),
runs interleaved v2, v3, v2, v3:

| Run | Host load | Mean CPU ms | p99 CPU ms | p99 latency ms | Local / regional / long ms | Logical bytes/trip | States mean / max | Ready |
|---|---:|---:|---:|---:|---|---:|---|---:|
| v2-1 | 29 % | 23.6 | 78 | 76.3 | 15.8 / 20.0 / 36.8 | 1,512,564 | 25,870 / 208,853 | 0.95 s |
| v3-1 | 31 % | 20.7 | 62 | 66.1 | 13.8 / 17.4 / 32.7 | 1,475,128 | 25,870 / 208,853 | 0.93 s |
| v2-2 | 39 % | 21.3 | 62 | 69.3 | 14.2 / 17.8 / 33.6 | 1,512,564 | 25,870 / 208,853 | 0.95 s |
| v3-2 | 30 % | **19.9** | 62 | **62.9** | 13.2 / 16.8 / 31.2 | 1,475,128 | 25,870 / 208,853 | 0.97 s |
| long PM, v2 | 37 % | 33.7 | 94 | 90.0 | – / – / 33.7 | 1,615,762 | 50,700 / 150,034 | 0.94 s |
| long PM, v3 | 5 % | 33.0 | 78 | 79.5 | – / – / 33.0 | 1,565,036 | 50,700 / 150,034 | 0.93 s |

- v3 against v2 on the same trips: −6.5 % to −12 % CPU in the two pairs, and −2.5 % logical bytes/trip, from the
  smaller transit chunks. A short test run (7 s) of this work overlapped one of the first two runs.
- `states` (mean 25,870, max 208,853 on G7a; 50,700 / 150,034 on long PM) equal WP-B's figures exactly (section 16).
- Peak working set 318-322 MB. The page cache peaked at 163 MB of its 200 MB.

The recommended run mode is 2 threads with one shared 2 x 150 MB cache, `--require-bounds`, under a Job Object of
2 CPUs and 1 GB. CPU is thread CPU over all 2,400 trips, failures included:

| Run | Host load | Route wall | CPU ms/trip | p99 latency ms | Peak job commit (proxy) | Ledger steady (proxy) | Logical MB/trip |
|---|---:|---:|---:|---:|---:|---:|---:|
| v3, threads, run 1 | 9 % | 27.9 s | 21.0 | 71.2 | 475.0 MB | −0.160 | 1.192 |
| v3, threads, run 2 | 13 % | 29.8 s | 22.1 | 81.2 | 477.4 MB | −0.158 | 1.192 |
| v3, threads, run 3 | 23 % | 28.0 s | 19.5 | 72.9 | 476.5 MB | −0.159 | 1.192 |
| v3, 2 processes, 150 MB each | 29 % | 26.3 s | 18.6 | 73.5 | 564.5 MB | −0.170 | 1.288 |
| v3, 1 worker, 300 MB | 24 % | 45.0 s | 17.3 | 59.5 | 455.1 MB | −0.170 | 1.455 |
| v2, threads | 12 % | 28.0 s | 21.5 | 73.3 | 474.8 MB | −0.143 | 1.210 |
| v3, threads, dense 12,000 trips | 22 % | 142.4 s | 20.9 | 73.1 | 485.0 MB | −0.127 | 0.856 |

- **Throughput.** 2,400 trips take 28 s on 2 threads: 86 trips/s, about 3x the 27.8 trips/s that G9 needs on this
  host.
- **Dense set.** 12,000 trips route in 142 s (84 trips/s). 11,928 route; 52 fail with `NoRouteError` and 20 with
  `SnapError`, all counted.
- **Thread CPU.** Per-thread CPU (`time.thread_time`) leaves out time spent waiting for the GIL. Section 13 explains
  why route wall, not thread CPU, is the G9 figure.

### G8 in detail

- **Disk.** Random reads, unbuffered, QD1 (`benchmarks.multistate diskread`, 2,000 reads, seeds 52-54), at the
  mean read size of 43.7 KB:
  - 40 KiB on `details.bin`: 157.3, 152.8 and 159.9 MB/s;
  - 40 KiB on snap.bin v2: 127.6, 131.5 and 134.5 MB/s;
  - median of the six: 143.7 MB/s; 256 KiB: 480.2 MB/s.
- **Bytes per trip.** The two-thread runs read 1.192 MB/trip of package files (`file_io_routing`):
  - `pages.bin` 712 KB, `details.bin` 190 KB, `transit.bin` 110 KB and snap.bin 85 KB;
  - package tiles for the 1-in-1,000 path check, 96 KB.
- **G8.** 1.192 x 27.8 = 33.1 MB/s, against 0.5 x 143.7 = 71.9 MB/s: ratio **0.46**. Against the slowest reading
  (127.6 MB/s) the ratio is 0.52. The dense set reads 0.856 MB/trip: ratio 0.33. Processes read 1.288 MB/trip
  (0.50) and one worker 1.455 MB/trip (0.56).
- **The burst rate** was 102.6 MB/s, because the run routes 3x faster than required. It is context only (#123).
- **These are logical reads.** Windows has no per-job physical read counter, so `opennav tiles measure` fails
  `io_within_disk_budget` closed with "physical reads not measured". The disk counters for the whole system read
  8-234 MB per run, about 0.1 MB/trip, because the sidecar was in the OS cache. Physical reads on a cold national
  disk need the Linux meter (`io.stat`), as in G6.

### G6

- **Qualifying (Linux cgroup v2, Atlanta 64 tiles, 2 workers).** Gate: `memory.peak` at most 350 MB, oom 0, ledger within 15 %.
  - Run 50255766428 (WP-C's rebased head, the merged code): processes 129.9-131.5 MB (v3: 130.2), threads
    107.6-108.6 MB (v3: 108.1). Every gate run passed (section 18).
  - Run 50263291678 (this work, task 4): v3 with WP-B bounds, thread mode, G6 shape. 106.9-109.0 MB, oom 0,
    steady −0.03 to −0.11. All 6 runs passed.
  - Run 50280928647 (this PR's measure job, head `0d484e5`): processes 130.2-130.4 MB, threads 106.8-107.0 MB
    (v3: processes 130.3, threads 106.4), steady −0.078 to −0.085, physical reads 2.38-3.51 MB per trip
    (G8 ratio 0.079-0.116 at 1,679.6 MB/s). All 6 gate runs: "pass (qualifying cgroup v2 measurement)"; output `575e8e8d`.
  - **G6 passes** with about 3x headroom.
- **Proxy (Windows, multi-state package).**
  - Peak job commit: 475-477 MB for 2 threads on one 300 MB cache, 565 MB for 2 processes.
  - The ledger's steady reading is −0.13 to −0.17, outside the 15 % rule in 5 of 7 runs. This is the Windows
    commit gap of section 14: 65-71 MB that no ledger line explains. Linux passes the same rule (task 4 below).
  - No limit hits. Every trip was accounted for.

### G7b

| | Measured (25.0 M edges) | *Extrapolation (x 6.32, ~158 M edges)* |
|---|---:|---:|
| package | 6.19 GB | ~39 GB |
| v3 sidecar | 3.85 GB | ~24 GB |
| of which the overlay (transit cores, unpack blocks, bounds, landmarks) | 0.79 GB | ~5 GB |
| loaded bound graph (0.02 + major + traffic, landmarks) | 28.7 MB | ~185-210 MB (section 16, by group counts) |
| sidecar preparation (direct v3 + bounds) | 559 + 14 s on 6 workers (2,551 CPU-s) | ~4.5 CPU-h: *estimate* 20-30 min on 14 workers |
| package build | 615 s on 4 workers, 2,225 CPU-s, 2,132 MB peak (task 3, with snap-order) | ~6.9 CPU-h (section 5) |

The national v3 sidecar (~24 GB, *extrapolated*) plus the package (~39 GB) and input (~5-7 GB) is about 70 GB. That
fits the 140 GB target host with room for the build spills (~41 GB, deleted before preparation).

### P1-P6 and G4 on graph build 2 (Atlanta, 16 / 64 / 256 tiles)

[tile-gates.md](tile-gates.md) measured P1-P6 on graph build 1 packages, then re-ran only P1 (64 tiles), P7 and P8
on graph build 2. This section re-runs every P1-P6 phase on graph build 2, at all three cuts, on the merged code:
`benchmarks.tile_gates` with `--graph` (added here) pointing at a fresh `build_graph` of the Atlanta parquet
(`GRAPH_BUILD = 2`; 1,010,903 edges, 190 s). The cached region `graph.pkl` is graph build 1. Packages were built
with `benchmarks.native_tiles_atlanta build --graph` and prepared `--compact`. Outputs are in
`step8-final\gates-gb2\` (`report.json`).

The corpus regenerates with the same seeds and draws the same counts as before: 7,820 candidates, 109 no road,
127 unreachable, 2,584 stratum full, 26,541 near-cut draws. That gives 5,000 P2 pairs, 5,000 G4 trips and 2,095
P3 items.

| Test | t16 | t64 | t256 | Verdict |
|---|---|---|---|---|
| P1 build | 0 missing / extra / dup / unresolved, every field diff 0; 13,152 cross-tile arcs | same; 27,973 | same; 57,600 (graph build 1: 57,593) | **pass** |
| P2 search (5,000 pairs) | 4,999 match + 1 equal-cost alternative (`p2:3314`); 0 snap differences, 0 missing | same | same | **pass** (tie listed) |
| P3 boundary turns | 425 cases (21 bans, 404 entries): 421 match + 0 alt. + 4 same failure | 901 (48, 853): 893 + 3 + 5 | 1,899 (114, 1,785): 1,887 + 7 + 5 | **pass** (ties listed) |
| P4 snap | 18,000 random: 17,991 identical + 9 no road in both; 2,000 within 10 m of the cut: 2,000 identical; 0 ties flagged, 0 differences | same | same | **pass** (exact) |
| P5 metrics (f64) | 4,999 identical-path pairs: max relative ETA error 0, distance 0, 0 over 1e-9 | 0, 0, 0 | 1.4e-16, 0, 0 | **pass** |
| G4 (12,036 routes per cut) | 0 unpacked edges disallowed by the package, 0 outside the monolithic graph | 0, 0 | 0, 0 | **pass** |
| Native routing wall | 873 s (route 816 s) | 238 s | 233 s | – |

Every path difference against the oracle, in every phase and cut (7-8 per cut, P3 items of other cuts included),
is an exact tie: |Δcost| ≤ 2.8e-14 s, |ΔETA| ≤ 1.4e-14 s, |Δdistance| ≤ 3.6e-12 m. Matching paths agree on cost
within 5.9e-12 s.

**P6 / G5.** 10,000 trips under 9 configurations give **one digest**, `eee9b8e8…`, with 0 differing trips. Each
configuration has 9,947 ok, 2 no road and 51 unreachable.

| Configuration | s |
|---|---:|
| 1 worker, 64 MB, OD order | 136 |
| 2 workers, 64 MB, OD order | 67 |
| 2 workers, 64 MB, tile order | 89 |
| 1 worker, 0 B cache | 783 |
| 1 worker, 2 GB cache (unbounded) | 157 |
| 1 worker, 64 MB, random order | 166 |
| 2 workers, 64 MB, input order, chunk 97 | 101 |
| 2 threads, 2 x 64 MB shared, OD order | 92 |
| 2 threads, 2 x 2 MB shared (evicting), input order, chunk 7 | 209 |

P1-P6 therefore hold on graph build 2 as they did on graph build 1. The counts are the same, except P3, whose
items moved with the 87,126 shifted nodes: 1 more ghost restricted entry at t256, and the ties fall on different
cases.

### Streaming snap-order on the five-state data (task 3)

WP-D proved `build-streaming --snap-order` on Atlanta only, because the monolithic oracle did not fit in memory at
multi-state scale. This section adds the five-state evidence.

**1. The five-state package with snap-order.**
- Command: the section 1 build (`--tile-edges 15000 --workers 4 --memory-mb 3000 --national`, the six anchors,
  `--data-version multistate-2026-11-18.0`) plus `--snap-order`, at `de32cda`, into a new directory.
- Cost: 615 s wall (map 432, nodes 85, route 6, edges 27, index 15, tiles 40), 2,225 CPU-s, peak process-tree
  RSS 2,132 MB. That is the same peak as `ms2-pkg`'s build without snap-order (2,135 MB). Minimum free disk was
  122 GB.
- **Tiles and manifest are byte-identical to `ms2-pkg`.** `ms2-pkg` was built at `2fa4c39` without
  `--snap-order`. All 1,667 tile SHA-256 values match, and `manifest.json` matches byte for byte. So:
  - the snap-order option changes no tile;
  - a rebuild at the merged head reproduces the package;
  - every sidecar of `ms2-pkg` serves the new package unchanged.
- `snap-order/` is 99,993,664 bytes (4 bytes per edge, 1,667 files), plus `snap-order.json`.

**2. Why the full oracle does not fit.** `write_snap_order(build_graph(...))` on the Charlotte clip (981,012
edges) peaked at 2,377 MB RSS and 2,708 MB private, about 2.4-2.8 KB per edge. For 24,998,416 edges that is about
60-70 GB (*extrapolated*). That is far above the ~10 GB stop and the 16 GB of this host, so it was not started.
The comparison was done on geographic clips of the same parquet instead.

**3. Clips: streaming against the oracle, byte for byte.** Each clip was cut with `benchmarks.multistate clip`,
which keeps the parquet's row order. Two packages were then built: `build-streaming --national --snap-order` and
the same without `--snap-order`. `write_snap_order(build_graph(clip))` was run on the second.

| Clip | States | Rows / edges | Tiles | Oracle: wall, peak RSS | `snap-order/` + index | Tiles + manifest |
|---|---|---|---:|---|---|---|
| Charlotte (`clips/charlotte.parquet`) | NC, SC | 333,478 / 981,012 | 66 | 158 s, 2,377 MB | **identical** (66 files, 3,924,048 B) | identical |
| Chattanooga (`-85.75,34.75,-85.00,35.30`) | TN, GA, AL | 94,890 / 287,951 | 20 | 48 s, 746 MB | **identical** (20 files, 1,151,804 B) | identical |

**4. The full package against the clip oracles.** The snap-order rank is the edge's index in the monolithic
`build_graph` order. Edges are appended per parquet row, in row order. A clip keeps the parquet's row order, so a
clip graph's edge order is the full monolith's order restricted to the clip. That gives a check of the
**five-state** `snap-order/` that needs only the clip graph:
- every clip edge must be in the package;
- sorted by clip index, the full-package ranks must strictly increase.

`python -m benchmarks.step8 order-consistency` results:

| Clip graph | Clip edges | Found in the five-state package | Rank inversions | Ranks |
|---|---:|---:|---:|---|
| Charlotte | 981,012 | 981,012 | **0** | unique, 13,664,483-21,492,888 |
| Chattanooga | 287,951 | 287,951 | **0** | unique, 5,223,010-9,403,036 |
| Atlanta (`clips/atlanta.parquet`) | 1,010,903 | 1,010,903 | **0** | unique, 6,989,114-9,680,781 |

Charlotte and Chattanooga match byte for byte, and the five-state `snap-order/` orders all 2,279,866 clip edges
of three metros as their oracles do. That covers NC/SC, TN/GA/AL and Atlanta.
- **Measured:** the clips, and the five-state file's order on 2.28 M of its 25.0 M edges.
- **Not measured:** byte identity of the whole five-state file against a full monolith, which does not fit.

**5. Snap ties and P4 on the five-state package** (`tile_gates r5ms --pairs 20000`). Each metro has 20,600
points: the 600 endpoints of the section 3 parity trips plus 20,000 random clip nodes, jittered by up to 0.0002
degrees. The oracle is graph build 2 of the metro's clip. Both runs used the native router (Rust snap.bin v2) on
the step 8 v3 sidecar, and each snap was also checked against the Python tile snap.

| Package | Metro | Identical | No road in both | Differ | of which tie-flagged | Untied differences | Tie-flagged in all | Rust vs Python snap |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `ms2-pkg` (no snap-order) | Atlanta | 20,259 | 9 | 332 | 332 | 0 | 597 | 0 differ |
| | Charlotte | 20,235 | 7 | 358 | 358 | 0 | 639 | 0 differ |
| **with `--snap-order`** | Atlanta | **20,591** | 9 | **0** | 0 | 0 | **0** | 0 differ |
| | Charlotte | **20,593** | 7 | **0** | 0 | 0 | **0** | 0 differ |

- **Without snap-order**, 597 and 639 snaps were flagged as ties, 2.9-3.1 % of the points. Of those, 332 and 358
  resolved to an edge other than the oracle's, and 265 and 281 resolved to the same edge.
- **With snap-order**, no snap was flagged and none differs. Flags now mark only genuine KD-tree boundary ties
  (snap.py); none occurred.
- **P4 snap parity is exact** on the five-state package for these two metros: 41,184 of 41,200 identical, and the
  other 16 have no road within the radius in both.
- `--snap-order` stays opt-in (WP-D). For step 9, see the commands below.

### Allocator for G9 (task 4, Linux CI)

The question: which glibc setting should G9's thread-mode run use? WP-A recommended
`MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500` over the mmap pin (`MALLOC_MMAP_THRESHOLD_=131072`), on v2 and before
WP-B and WP-C. This A/B repeats it on the recommended sidecar shape.

**Setup.**
- Branch `ci/step8-alloc-ab` (not merged), `gh workflow run measure.yml`, run 50263291678. The code was `de32cda`
  plus a measure step that replaced the usual one.
- Runner: Intel Xeon 6975P-C, 4 CPUs, kernel 7.0, uncached disk 1,931 MB/s.
- Sidecar: Atlanta 64 tiles, compact sidecar written directly, upgraded to v3, then WP-B bounds (0.02 + major
  0.001 + traffic). Every run used it, in thread mode with one shared cache and `--require-bounds`.
- Page cache dropped before each run; qualifying cgroup meter.

| Setting | G6 shape: 100 trips, 2 x 32 MB, 350 MB cap (2 runs) | 2,000 trips, 2 x 32 MB, 1 GB cap (3 runs) | 2,000 trips, 2 x 150 MB, 1 GB cap (3 runs) |
|---|---|---|---|
| glibc defaults | 108.3-109.0 MB, steady −0.11 | 129.7-132.5 MB, steady **−0.22 to −0.24 (fails)**, 6.99 ms | 167.7-168.2 MB, −0.09 to −0.10, 6.30 ms |
| `MALLOC_MMAP_THRESHOLD_=131072` | 106.9-107.1 MB, −0.07 | **119.5-119.9 MB**, −0.11 to −0.12, 7.28 ms | 167.1-167.4 MB, −0.07 to −0.08, 6.44 ms |
| **`MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500`** | 108.2 MB, **−0.03** | 131.0-132.5 MB, **−0.06 to −0.08**, **7.02 ms** | 167.3-167.4 MB, −0.05, **6.31 ms** |
| `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=100` | – | 128.7-131.4 MB, −0.06 to −0.07, 7.03 ms | 167.1-167.6 MB, −0.05, 6.33 ms |

Each cell gives peak `memory.peak`, the steady ledger reading and mean CPU per trip.
- **Outputs.** Every run's output was identical: `575e8e8d…` for G6, `066dc389…` for 2,000 trips, the same as
  sections 15-18. 0 OOM kills. Bounds were loaded in every run.
- **Ledger.** The 2,000-trip ledger failure with glibc defaults reproduces on v3 with the WP-B bounds, at the
  tight 2 x 32 MB budget (−0.22 to −0.24). At 2 x 150 MB every setting passes. Atlanta's whole working set then
  fits in the cache (0.27 MB read per trip, against 1.55 MB at 32 MB), so the allocator sees little churn.
- **Arena 2 with trim 500 against the mmap pin.**
  - It passes the steady rule with the most margin in every configuration: −0.03 to −0.08, against −0.07 to −0.12
    for the pin.
  - It costs 3.6 % less CPU (route wall −2.8 %) at 32 MB and 2.0 % less (−1.7 %) at 150 MB.
  - Its peak is 11-13 MB (about 10 %) higher at 32 MB, 1 MB higher at the G6 shape, and level at 150 MB.

**Recommendation.** G9 should use `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500`. This confirms WP-A on the current
sidecar and code, with the same caveat:
- Atlanta is not the national package. Its peak cost (+10 % at a churning budget) is measured; the national cost
  is not.
- Run both settings on the national 2,000-trip sample first. If arena 2 leaves less than about 150 MB of headroom
  under 1 GB, use the mmap pin (memory over CPU).
- glibc defaults must not be used: they fail the ledger rule.

### Recommended national commands (step 9)

This list replaces section 9's for the sidecar and the measured run. Package flags and anchors are unchanged. Times
are *estimates* scaled from this section.

```powershell
$env:PATH = "$HOME\.cargo\bin;$env:PATH"
cargo build --offline --release --lib --manifest-path native/Cargo.toml --target-dir D:\opennav\native-target
$env:OPENNAV_TILE_LIBRARY = 'D:\opennav\native-target\release\opennav_shortcuts.dll'
# 1. package (~30-45 min). --snap-order adds the exact snap tie order: 4 B/edge (~0.6 GB), same tiles (task 3)
python -m benchmarks.procmon --out us-build.json --watch D:\opennav\us-pkg --watch D:\opennav\us-pkg.work --min-free-gb 15 -- `
  python -m opennav.tiles build-streaming D:\opennav\us-segments D:\opennav\us-pkg --tile-edges 15000 `
  --workers 14 --memory-mb 20000 --national --anchor ... --data-version us-2026-11-18.0 --snap-order
# 2. the v3 sidecar in one pass: v3 search cores, snap.bin v2, 8 landmarks, components.bin; no v1 files and no
#    conversion (~20-30 min). The bounds cell here does not matter: step 3 replaces bounds.bin, landmarks.bin and
#    the index, and the result is byte-identical whatever cell step 2 used (checked: 0.05 vs 0.02 on Atlanta)
python -m benchmarks.procmon --out us-prepare.json --watch D:\opennav\us-pages-v3 --min-free-gb 15 -- `
  python -m benchmarks.multistate prepare D:\opennav\us-pkg D:\opennav\us-pages-v3 --compact --core-format 3 `
  --workers 14 --bounds-cell 0.05 --max-tiles 100000 --max-ghosts 10000000 --max-groups 2000000 --max-arcs 100000000
# 3. WP-B bounds, in place (~2-5 min): 0.02-degree cells, motorway and trunk groups on a 0.001-degree grid,
#    traffic deltas
python -m benchmarks.procmon --out us-bounds.json --watch D:\opennav\us-pages-v3 --min-free-gb 15 -- `
  python -m benchmarks.multistate bounds D:\opennav\us-pkg D:\opennav\us-pages-v3 --bounds-cell 0.02 --major-cell 0.001 `
  --workers 14 --max-tiles 100000 --max-ghosts 10000000 --max-groups 2000000 --max-arcs 100000000
#    From an existing v2 sidecar instead: run step 3 on it, then
#    python -c "import sys; from opennav.tiles import TileStore; from opennav.tiles.compact import upgrade_sidecar; print(upgrade_sidecar(TileStore(sys.argv[1]), sys.argv[2], sys.argv[3]))" D:\opennav\us-pkg D:\opennav\us-pages-v2 D:\opennav\us-pages-v3
#    It rewrites only transit.bin (3 s here) and hard-links the rest: the same bytes as steps 2-3 (task 1).
# 4. trips; disk rate at the mean read size (~44 KB); a single-process G7a check
python -m benchmarks.multistate trips D:\opennav\us-pkg us-trips.csv --n 100000 --pool 400000 --seed 52
foreach ($s in 52, 53, 54) { foreach ($f in 'details.bin', 'snap.bin') {
  python -m benchmarks.multistate diskread D:\opennav\us-pages-v3\$f --block 40960 --n 2000 --seed $s } }
python -m benchmarks.multistate native D:\opennav\us-pkg D:\opennav\us-pages-v3 us-trips.csv us-g7a.json --limit 5000 `
  --cache-bytes 400000000 --max-states 5000000
```

Then, on the Linux G9 host (qualifying cgroup meter; swap off):

```sh
# 5. allocator check on the national sample: both settings must pass the ledger rule. Keep arena 2 unless its
#    peak leaves less than ~150 MB under 1 GB (task 4). glibc defaults fail the ledger rule; do not use them
for env in "MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500" "MALLOC_MMAP_THRESHOLD_=131072"; do
  env $env python -m opennav tiles measure --meter cgroup --engine native-tiles --package us-pkg --pages us-pages-v3 \
    --trips us-trips.csv --limit 2000 --workers 2 --worker-mode threads --thread-cache shared --chunk 500 \
    --cache-bytes 200000000 --memory-max 1000000000 --require-bounds --disk-read-mb-s <rate from step 4> \
    --report "us-2000-${env%%=*}.json"
done
# 6. G9 (#52)
MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500 python -m opennav tiles measure --meter cgroup --engine native-tiles \
  --package us-pkg --pages us-pages-v3 --trips us-trips.csv --workers 2 --worker-mode threads --thread-cache shared \
  --chunk 500 --cache-bytes 200000000 --memory-max 1000000000 --require-bounds \
  --disk-read-mb-s <rate from step 4> --disk-label "<disk class>" --report us-g9.json
```

- **`--cache-bytes 200000000`** with 2 threads gives one shared 400 MB budget. The national bound graph (~185-210
  MB loaded, *estimate*, section 16) is charged to it. `--require-bounds` fails the run rather than silently
  dropping a bound graph that does not fit.
- **If step 5 shows too little headroom:** lower the budget (section 13: −180 MB of peak for +6 % bytes at half
  the budget), or use 0.03 + major + traffic bounds (~140 MB, section 16).
- **`max_states`** stays at the router default of 5,000,000.
- `OPENNAV_PAGE_EVICTION=segmented` is not supported by the v3 chunk store (section 18), so v3 runs use the
  default order.

### What this PR changes

Harnesses and one small API fix. No routing semantics changed, no design fallback (F3/F4) was used, and `max_states`
is unchanged.

- **`benchmarks/step8.py` (new).**
  - `g4` routes many trips with the native router. It checks every unpacked route against the package alone, in
    two passes over the tiles. `--cross-check N` compares the verdicts with `PathChecker` on N real routes and on
    forged copies.
  - `order-consistency` checks a package's snap-order ranks against a clip's build graph.
  - Tests: `test_batch_path_check_gives_the_path_checker_verdicts` and
    `test_snap_order_consistency_against_the_build_graph`.
- **`tile_gates --graph` and `native_tiles_atlanta --graph`.** P1-P6 can now run on a graph build 2 oracle and
  packages. The region's `graph.pkl` on this host is still graph build 1 (11 December), and the harness had no other
  way to use another graph. Test: `test_tile_gates_oracle_graph_can_be_given`.
- **`RoadGraph.save` accepts a `str` path**, as `RoadGraph.load` does. It raised `AttributeError`, which broke the
  first clip-oracle run here. Test: `test_graph_save_accepts_a_str_path`.

**Noted, not changed:**
- `benchmarks.multistate clip --bbox -85.75,...` fails in argparse: a value that starts with `-` is read as an
  option. Write `--bbox=-85.75,...`.
- On Windows, `opennav tiles measure --disk-read-mb-s` always fails `io_within_disk_budget`, because there is no
  physical read counter. That is fail-closed by design; G8 above uses the logical bytes instead.

**Data on the host** (`opennav-data\step8-final\`):
- kept: the v2 and v3 sidecars (v3 hard-links the files it shares with v2), the five-state package with snap-order
  (6.29 GB), the frozen native library and the run JSON and logs (11.8 GB in all);
- deleted: the direct-v3 duplicate, the cold-start copy, the clip packages, parquet and graphs, the graph build 2
  gate packages and graph, and the build spills.
