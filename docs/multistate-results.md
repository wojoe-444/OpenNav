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
| mean CPU per trip (2,400 trips, failures included) | <= 50 ms | **71.1 ms** (61 excluding the ~10 ms of snapping) | **FAIL** |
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
# 3. trips, G7a/G8 on one process, then the 2-worker batch under the meter
python -m benchmarks.multistate trips D:\opennav\us-pkg us-trips.csv --n 100000 --pool 400000 --seed 52
python -m benchmarks.multistate native D:\opennav\us-pkg D:\opennav\us-pages us-trips.csv us-g7a.json --limit 5000
python -m opennav.measure --engine native-tiles --package D:\opennav\us-pkg --pages D:\opennav\us-pages `
  --trips us-trips.csv --workers 2 --chunk 500 --cache-bytes 150000000 --memory-max 1000000000 `
  --disk-label "NVMe, local" --report us-g9.json
```

- **Disk:** the input is about 5-7 GB, the package about 39 GB and the sidecar about 60 GB, so about 105 GB
  persist. The build adds about 41 GB of spills on top of the package, which are deleted before preparation
  starts. That fits in 140 GB with about 30 GB spare, but leaves no room for a second sidecar variant: rebuild
  bounds in place with `bounds` instead.
- **Time for #52:** at the measured 71 CPU-ms/trip, 100,000 trips take 7,100 CPU-s, which is 3,550 s on 2 workers
  with no slack against the 3,600 s limit. Long national trips cost more, so **G9 is expected to fail on time
  unless the kernel gets faster** (section 4).
- **Memory:** G9 needs a Linux cgroup host (R9). Windows runs are proxies only.
- **Anchors:** the national anchor list (metro boxes or CBSA) is still open (R4). Traffic outside the anchors is
  free flow.
