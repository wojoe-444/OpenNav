# National (Lower 48) package and the first 100,000-trip runs (#56 step 9, #52)

Step 9 of [national-tiles.md](national-tiles.md): the first national build, its query sidecar, and #52's 100,000-trip
run on the current kernel. Every number below is **measured** unless it is marked *estimate*. Runs under the Windows
Job Object are a **proxy, not a G9 measurement**: a Job Object caps commit, not cgroup `memory.peak`, and it does not
charge the file cache ([measurement.md](measurement.md)).

**Summary.**

- The national package builds: 177,727,408 directed edges, 75,439,009 nodes, 11,848 tiles, 42.9 GB, in 3,219 s
  with 12 workers (driver peak 2.0 GB private after #119).
- On the kernel at `b29cc1c` (before #126-#133) the 100,000-trip run did not fit 1 GB: both workers died at the
  first long search (run A). Under a 4 GB Job Object it routed 98,724 / 100,000 in 9,253 s cold (run B) and
  11,292 s warm on a busier host (run C), peak job commit 1.92-1.97 GB.
- On the kernel at `69e0a29` (#126-#133, thread mode, compact v2 sidecar with native snapping), a 2,000-trip
  national sample peaks at **675 MB** under the 1 GB Job Object and routes the same 1,974 trips to the same
  metre and second as the old kernel, plus the 3 that hit the old state limit.
- On that kernel the full 100,000 trips run **under the 1 GB Job Object proxy**: 98,859 routed, peak job commit
  **808.6 MB** cold and 803.1 MB warm, 0 limit hits, but **6,075 s cold and 5,971 s warm** against 3,600 s (runs D, E).
  All 98,724 trips that the old kernel routed have the same distance and duration; of its 206 state-limit trips, 135
  now route, 29 are unreachable (now `NoRouteError`) and 42 still hit the limit (all long, ≥ 3,896 km).
- On `69e0a29` with that sidecar, **G9 time fails on the Windows proxy** (about 1.7x the limit) and G8 fails narrowly
  (*estimate*: 11.0 MB/trip, 1.12x the budget; 5.4x on the old kernel).
- **On the qualifying host** (this machine's WSL2 VM, cgroup v2 meter, `de32cda` with the tighter bounds of #137 and
  v3 cores of #136, sidecar prepared in the VM), **all 100,000 trips run within every G9 limit, cold and warm**:
  98,901 routed, 0 state-limit errors, **route wall 1,841 s cold and 1,720 s warm**, **`memory.peak` 779.6 MB and
  730.8 MB**, 0 OOM kills, swap 0. Routes are identical to the Windows runs. G8 passes there (*estimate*, VM device
  counter: 0.23 of the budget). The setup deviates from wsl-host.md in four stated ways (section 11).
- **Conforming run, no recipe deviations** (section 11, last subsection): the same commit, sidecar and settings on
  the exact wsl-host.md recipe (delegated cgroup with `io`, cpuset pin to 2 CPUs, `read_ahead_kb=128`,
  `drop_caches` before cold; root via `wsl -u root`). **G9 passes cold and warm**: 98,901 routed, 0 state-limit
  errors, **route wall 1,654 s cold and 1,622 s warm**, **`memory.peak` 724.4 MB and 678.9 MB**, 0 OOM kills, swap
  0, every report check ok. **G8 passes, measured from `io.stat`**: 1.96 MB per trip physical, 0.24 of the budget.
  Output identical to the earlier runs. The host was not idle (about 19 % median CPU outside the VM, mostly a
  second Hyper-V VM; a game ran during the last 3.7 min of the warm run); that can only lengthen wall times.

## 1. Host and commits

| | |
|---|---|
| Machine | walter-b737: AMD Ryzen 7 7700X (8 cores / 16 threads), 31.1 GB RAM, Windows 11 Pro 10.0.26300, Python 3.12.16 |
| Disk | MSI M461 1 TB NVMe SSD (C:), NTFS |
| Load | **Shared host.** Other agents' builds, a game (javaw, about 8.7 GB) and the WSL2 VM ran during most runs; at idle the host sat at 20-25 % CPU, with logical CPUs 0, 1, 4, 5 and 9 at 40-56 %. Wall times are this host's, under this load |
| Native library | `cargo build --release --lib` of the run's commit, loaded through `OPENNAV_TILE_LIBRARY` |

| Step | Commit |
|---|---|
| download | `8d19bb5` |
| build (attempt 2) | `8bc53bf` = `4539017` (#119) for every file the build reads |
| v1 sidecar (`prepare`) | `4539017` |
| old-kernel sample and runs A, B, C | `4539017` (sample), `b29cc1c` (runs; = #125's measure fix on top of `4539017`) |
| `components`, `compact` (v2 sidecar), snap v2 | `69e0a29` (#133) |
| new-kernel samples and runs D, E | `69e0a29` |
| WSL2 (Linux) sidecar, samples and qualifying runs | `de32cda` (#136; includes #132, #134, #137, #138) |

## 2. Data

```sh
python -m opennav.tiles.region acquire --bounds=-124.85,24.40,-66.88,49.39 --release 2026-11-18.0 --max-area 1450 \
  --out C:\Users\walte\opennav-data\conus-2026-11-18.0\segments.parquet --allow-network
```

| | |
|---|---|
| rows / row groups | 63,242,208 / 445 |
| bytes | 12,510,703,740 (17,416 MB downloaded, 18 min 10 s) |
| SHA-256 | `552ced987f1c0f22d98538de46caac907046888daa945c8345cbd38ae8018594` |
| release | Overture 2026-11-18.0 (still served on 17 Dec 2026) |

`manifest.json` (rows, bytes, SHA-256, release, commit) and the acquire tool's `segments.parquet.source.json` sit next
to the parquet, outside the repository.

## 3. Build

```sh
python -m opennav.tiles build-streaming segments.parquet conus-pkg --workers 12 --memory-mb 7000 --national \
  --anchors-file benchmarks/national/us-anchors.txt --data-version us-2026-11-18.0
```

**Anchors.** [`benchmarks/national/us-anchors.txt`](../benchmarks/national/us-anchors.txt) (#118) lists the 50
largest US metropolitan areas in MSA rank order, one box each: 1.0° for the top 5, 0.8° for ranks 7-16 and 0.55° for
the rest. Atlanta keeps the box that P8 calibrated (`-84.75,33.50,-84.20,34.05`); Birmingham, Charlotte, Nashville
and Raleigh keep their multi-state boxes. The boxes are hand-set squares around each core, **not CBSA polygons**
(R4 stays open). Each anchor gets its own urban normaliser, core and `lat0`; the lowest anchor bit wins where boxes
overlap. **Outside the 50 boxes traffic is free flow** (factor 1.0), and the traffic model is calibrated only for
Atlanta (P8): the other 49 metros use Atlanta-shaped parameters.

| Output | Measured |
|---|---:|
| directed edges | 177,727,408 |
| nodes | 75,439,009 |
| tiles | 11,848 (median 15,001 edges, min 11,992) |
| arcs / ghost arcs | 329,366,039 / 4,527,988 |
| turn bans / cross-tile edges | 440,879 / 1,163,628 |
| package bytes | 42,861,380,208 (median tile 3.5 MB, max 9.46 MB) |
| `proj_lat0` | 38.799599 |
| urban table | 72,422 cells over 50 domains |

Anchor node counts for Atlanta (435,503), Birmingham, Charlotte, Nashville and Raleigh equal the multi-state run's.

| Stage | map | nodes | route | edges + urban | index | tiles | **total** |
|---|---:|---:|---:|---:|---:|---:|---:|
| wall (s) | 981.7 | 593.9 | 110.7 | 601.4 | 177.0 | 679.0 | **3,219.4** |

| Resource (`benchmarks.procmon`, 4 Hz) | Measured |
|---|---:|
| wall | 3,220.9 s |
| CPU (sampled, whole tree) | 11,606 s |
| peak tree RSS | 5,769 MB (14 processes) |
| driver | 1,989 MB private, 3,127 MB working set |
| each worker | about 414 MB |
| peak disk (package + work dir) | 88.6 GB; at least 251.7 GB stayed free |

The work directory was deleted after the build.

**Attempt 1 failed** (`MemoryError` in the node stage after 1,911 s, driver 13.7 GB private). pyarrow's
`ParquetFile` pre-buffers column chunks and kept every chunk read so far: the Arrow pool held 1,081 MB at 400 batches
with the default, against 62 MB at 1,500 batches with `pre_buffer=False`. Fixed in #119; attempt 2's driver peaked
at 1.99 GB. #118 raised the anchor limit from 30 to 62 (64-bit anchor mask) and added `--anchors-file`.

## 4. Query sidecars

### v1 (`prepare`, commit `4539017`)

```sh
python -m benchmarks.multistate prepare conus-pkg conus-pages --workers 12 --bounds-cell 0.05 --max-tiles 100000 \
  --max-ghosts 10000000 --max-groups 2000000 --max-arcs 100000000
```

The 0.05° bound cell is the one [multistate-results.md](multistate-results.md) §9 asks for nationally.

| File | Bytes |
|---|---:|
| `snap.bin` (v1) | 49,890,986,480 |
| `pages.bin` | 13,570,656,320 |
| `transit.bin` | 3,694,641,294 (cores 812 MB, unpack 2.88 GB) |
| `bounds.bin` | 71,571,200 (228,559 groups, 5,010,089 arcs) |
| `index.json` | 5,090,501 |
| **total** | **67,232,945,795** |

Wall 1,764.9 s; CPU (sampled) 12,256 s; peak tree RSS 2,644 MB, at most 574 MB private per process; 27.1 GB of
pages read.

### v2 with native snapping (commit `69e0a29`)

| Step | Command | Wall | Peak | Output |
|---|---|---:|---:|---|
| components (into v1) | `benchmarks.multistate components conus-pkg conus-pages --workers 12` | 21.6 s | 1,204 MB tree | `components.bin` 4,753,096 B, 84,127 weak components |
| landmarks (into v1) + compact copy | `benchmarks.multistate compact conus-pkg conus-pages conus-pages-v2 --no-components` | 326.2 s | 377 MB | see below |
| snap v2 | `benchmarks.snap_v2 sidecar conus-pkg conus-pages-v2 conus-pages-v2s --workers 12` | 185.3 s | **10.3 GB driver** (fixed in #134) | `snap.bin` v2 13,253,687,560 B |

`conus-pages-v2s` (the sidecar of every new-kernel run) hard-links its other files from `conus-pages-v2`:

| File | Bytes |
|---|---:|
| `snap.bin` (v2) | 13,253,687,560 |
| `transit.bin` (v2: cores 630 MB, 751,930 unpack blocks 5.57 GB) | 6,199,628,810 |
| `pages.bin` (v2; 7,699 static pages) | 5,753,519,936 |
| `details.bin` | 2,843,638,528 |
| `bounds.bin` / `landmarks.bin` (8) / `components.bin` | 71,571,200 / 14,628,160 / 4,753,096 |
| **total** | **28,141,427,290** (+ `index.json` 4.25 MB) |

`benchmarks.snap_v2 sidecar` did not carry `details.bin` over from a compact sidecar; it was hard-linked by hand,
and #134 fixes the tool (it also bounds the driver's memory, which `Executor.map` let grow to 10.3 GB).

**Disk.** Raw parquet 12.5 GB + package 42.9 GB + v1 sidecar 67.2 GB + v2 files 14.8 GB + snap v2 13.3 GB = about
151 GB. All of it is kept (re-preparation may be needed after later kernel or layout changes).

## 5. Trips

```sh
python -m benchmarks.multistate trips conus-pkg us-trips.csv --n 100000 --pool 400000 --seed 52
```

| Class | Trips | Median great-circle | Other |
|---|---:|---:|---|
| local | 35,000 | 16 km | |
| regional | 35,000 | 97 km | |
| long | 30,000 | 1,505 km | p90 3,260 km, max 4,606 km |

Endpoints are road-weighted samples of the package, over 1,060 1° cells. The package bbox is a rectangle, so it
includes **southern Canada and northern Mexico fringes** (trip 0 ends in Chihuahua). Those roads are in the package
and the trips are routable; a "Lower 48 only" corpus would need a polygon filter. The first 2,000 trips (the samples
below) are 718 local, 687 regional and 595 long.

## 6. Old kernel (`4539017` / `b29cc1c`)

### 2,000-trip sample (one process, 150 MB cache, 5 M states; no meter)

| | Measured |
|---|---|
| status | ok 1,974; no route 22; state limit 3; snap error 1 |
| CPU per trip | mean **164.4 ms** (p50 31, p99 1,766); local 19.0, regional 32.8, **long 491.8 ms** |
| latency | p50 35 ms, p99 1,910 ms |
| logical bytes per trip | **53.3 MB** (p50 10 MB, p99 564 MB; long trips 159 MB) |
| cold start | ready 5.2 s; first query 10.2 s; peak working set 848 MB |

Long trips: CPU ≈ −44.9 + 0.32 ms per km; 1,000-2,000 km trips 416 ms and 133.5 MB, 3,000-5,000 km 1,141 ms, 387 MB
and 2,924 tiles.

### Run A: 1 GB Job Object, cold

2 workers (processes), 150 MB cache each, `--cpus 2` (affinity `0x3`). **0 of 100,000 routed.** Both workers died
with exit code `0xC0000409` (a Rust abort on a refused allocation) 8.3 s into routing; peak job commit 1,145 MB, 2
limit hits. The coordinator then waited forever for results that would never come; #125 makes it count a worker
that dies without reporting. The failed allocation was the label `Vec` doubling past 2^22 labels (about 201 MB at
once), which #133 replaced with 512 KiB slabs.

### Runs B and C: 4 GB Job Object proxy (above the gate), cold and warm

Same command with `--memory-max 4000000000`; cold after reading 55 GB of other files (`benchmarks/national/evict.py`,
which physically read 55.4 GB in 34 s); C ran right after B.

| | **B, cold** | **C, warm** |
|---|---:|---:|
| routed | 98,724 / 100,000 | 98,724 / 100,000 |
| errors | `SnapError` 1,070, `SearchLimitError` 206 | same |
| **route wall** | **9,253.4 s** | **11,292.4 s** |
| latency mean / p50 / p95 / **p99** / max | 180.9 / 23.8 / 911.7 / **1,916.0** / 21,037 ms | 220.5 / 26.1 / 1,044.9 / **2,342.3** / 56,802 ms |
| CPU per route (mean) | 162.0 ms | 173.4 ms |
| CPUs used (of 2) | 1.79 | 1.57 |
| **peak job commit** | **1,917.6 MB** | **1,973.5 MB** |
| peak process commit | 1,066.9 MB | 1,071.9 MB |
| limit hits / abnormal exits | 0 / 0 | 0 / 0 |
| ledger at peak / steady vs meter | −18.4 % / +55.8 % (fail) | −20.7 % / +57.5 % (fail) |
| logical file bytes | 5.28 TB (52.8 MB per trip, about 62 M reads) | 5.28 TB |
| output SHA-256 | `54c518a2…835f` | `54c518a2…835f` (identical) |

- **C is slower than B though warm.** It got 1.57 CPUs against 1.79: the job was pinned to logical CPUs 0 and 1,
  the busiest pair on this host (section 1). Neither wall time is a clean speed figure.
- **Physical reads** (host-wide `disk_io_counters`, every process on the host): about 136 GB during B and 143 GB during C,
  about 1.4 MB per trip. The Windows file cache, which the Job Object does not charge, absorbed the other 97 %.
- **Validation** (`benchmarks/batch_benchmark.py validate_output`): 98,724 distinct successes, 0 implausible rows, 0
  problems; scope **national** (1,049 1° cells, lat 24.40-49.42, lon −124.42 to −66.90, longest 4,585 km).
  Unexpected errors 1,276: "no route found" 964 (local 214, regional 382, long 368), "no drivable road within
  2000 m" 106, state limit 206 (local 10, regional 6, long 190). C's output is byte-identical, so the same holds.

## 7. New kernel (`69e0a29`): 2,000-trip samples under the 1 GB Job Object

Sidecar `conus-pages-v2s`; `--limit 2000 --workers 2 --chunk 100 --schedule od --cpus 2 --memory-max 1000000000
--require-bounds`. S runs had the default affinity (`0x3`, CPUs 0-1); T runs started the launcher with `start
/affinity C000`, so the job's two CPUs were 14-15 (one quiet physical core, still an SMT pair like a 2-vCPU cloud
instance).

| | S1 threads, one 300 MB cache | S2 threads, one 150 MB cache | S3 2 processes x 150 MB | **T1 threads, 300 MB (CPUs 14-15)** | T3 processes (CPUs 14-15) |
|---|---:|---:|---:|---:|---:|
| route wall | 193.8 s | 193.4 s | 124.5 s | **129.0 s** | 128.1 s |
| CPUs used | 1.04 | 1.63 | 1.97 | 1.81 | 1.98 |
| CPU per trip (thread CPU in thread mode) | 103.1 ms | 159.6 ms | 124.2 ms | 118.8 ms | 128.7 ms |
| latency p50 / p99 | 75.4 / 1,768 ms | 17.8 / 2,443 ms | 14.2 / 1,395 ms | 15.7 / 1,472 ms | 14.6 / 1,477 ms |
| **peak job commit** | 696.0 MB | 591.6 MB | 756.5 MB | **674.9 MB** | 751.8 MB |
| logical bytes per trip | 14.3 MB | 29.3 MB | 22.5 MB | 14.3 MB | 22.5 MB |
| ledger steady vs meter | −25.4 % | +0.8 % | −30.5 % | **−13.9 %** (pass) | −31.1 % |
| limit hits | 0 | 0 | 0 | 0 | 0 |

- **Same routes.** All five outputs are identical (`5adb6b07…`): 1,977 routed, 22 `NoRouteError`, 1 `SnapError`.
  Against old-kernel run B on the same 2,000 trips: **1,974 identical in distance and duration (0 differ)**; the 3
  trips that hit the old 5 M state limit (2,591-3,732 km) now route; the same 23 fail.
- **Threads vs processes.** On a quiet core pair they take the same wall time (129.0 vs 128.1 s); thread mode peaks
  77 MB lower, reads 36 % fewer bytes per trip (one shared cache) and passes the ledger rule. S1's 194 s was
  contention on CPUs 0-1 (1.04 CPUs used). The 100,000-trip runs therefore use T1's configuration.
- **Bytes.** `transit.bin` is 88 % of T1's bytes (25.2 of 28.5 GB): 589,426 reads, about 43 KB each.
- **Old kernel vs new** on the same trips: logical bytes 53.3 → 14.3 MB per trip (−73 %); peak under a Job Object
  1.92 GB (4 GB cap) → 0.67 GB (1 GB cap).

## 8. New kernel: 100,000 trips under the 1 GB Job Object (runs D and E)

Command (`C:\Users\walte\opennav-data\scripts\g9run2.cmd`): `start "" /b /wait /affinity C000 python -m
opennav.measure --engine native-tiles --package conus-pkg --pages conus-pages-v2s --trips us-trips.csv --workers 2
--worker-mode threads --thread-cache shared --cache-bytes 150000000 --chunk 500 --schedule od --cpus 2 --memory-max
1000000000 --require-bounds --disk-read-mb-s 544 --timeout 30000`. Before D, 62.4 GB of files the run does not read
(the v1 `snap.bin` and the raw parquet) were read through the cache (28.5 s); E ran right after D.

| | **D, cold** | **E, warm** |
|---|---:|---:|
| meter | Windows Job Object, 1,000,000,000 B, CPUs 14-15 (**proxy, NOT qualifying**) | same |
| routed | **98,859 / 100,000** | 98,859 / 100,000 |
| errors | `NoRouteError` 993, `SnapError` 106, `SearchLimitError` 42 | same |
| **route wall** | **6,074.8 s** | **5,970.6 s** |
| latency mean / p50 / p95 / **p99** / max | 121.5 / 15.6 / 665.9 / **1,485.8** / 3,628.6 ms | 119.5 / 14.5 / 673.8 / **1,528.0** / 3,452.8 ms |
| CPU per trip, all trips (thread CPU) | 108.0 ms | 109.6 ms |
| CPUs used (of 2) | 1.78 | 1.84 |
| **peak job commit** | **808.6 MB** | **803.1 MB** |
| limit hits / abnormal exits | 0 / 0 | 0 / 0 |
| ledger at peak / steady vs meter | −6.3 % / +3.6 % (**pass**) | −7.9 % / +3.3 % (**pass**) |
| logical file bytes per trip | **11.0 MB** (`transit.bin` 9.75, `pages.bin` 0.87, `details.bin` 0.20, path-check tile reads 0.18) | 11.2 MB |
| physical reads, host-wide (every process) | 128.5 GB (1.3 MB/trip) | 50.2 GB (0.5 MB/trip) |
| balance (CPU max / mean) | 1.008 | 1.000 |
| output SHA-256 | `8122f9a6…19c3` | `8122f9a6…19c3` (identical) |
| report checks failed | `state_limit_not_hit` (42), `io_within_disk_budget` (no physical counter on Windows) | same |

- **Validation** (`validate_output`): 98,859 distinct successes, 0 implausible, 0 problems; scope **national**
  (1,049 cells, lat 24.40-49.42, lon −124.42 to −66.90, longest 4,585 km). E's output is byte-identical.
- **Against the old kernel (run B), trip by trip:** all 98,724 trips routed by both have identical distance and
  duration. Of B's 1,276 errors: the 964 "no route found" are now `NoRouteError` (same trips); the 106 snap errors are
  unchanged; of the 206 state-limit trips, **135 now route**, **29 are `NoRouteError`** (an endpoint off the main
  network, now rejected by `components.bin` before searching) and **42 still exceed 5,000,000 states**: all long,
  3,896 km great-circle or more (median 4,123 km).
- **Time:** about 1.7x the 3,600 s limit on this proxy. CPU per trip fell from 162 ms (B) to 108 ms (−33 %), and the
  thread mode used 1.78-1.84 of the 2 CPUs.
- **Memory:** the Job Object charges commit, not the file cache; the 1.3 MB/trip of physical reads were served by
  the Windows cache, which a cgroup would charge. See section 11 for the qualifying meter.


## 9. G8 at national scale

G8 (design §12, owner decision on #123): physical bytes per trip x (100,000 / 3,600 s) ≤ 0.5 x the disk's measured
random-read rate (`python -m benchmarks.multistate diskread`, unbuffered 256 KiB reads at QD1).

| Block (unbuffered, 2,000 random reads on `snap.bin`, seeds 52 / 53) | 64 KiB | 160 KiB | **256 KiB** | 1 MiB |
|---|---:|---:|---:|---:|
| MB/s | 210 / 188 | 400 / 396 | **543 / 546** | 1,354 / 1,316 |

Budget: 0.5 x 544 = **272 MB/s**.

Windows has no per-job physical read counter, and the Windows file cache served about 97 % of the reads in runs B and C
(section 6), which a 1 GB cgroup could not do. On Linux CI the routing-phase physical reads were 1.014-1.017x the
logical bytes with the default `fadvise(DONTNEED)` policy ([measurement.md](measurement.md)). So these figures use
**logical bytes as the *estimate* of physical bytes**:

| Kernel | logical bytes per trip | required at 27.78 trips/s | ÷ budget |
|---|---:|---:|---:|
| old (`b29cc1c`, run B, 100,000 trips) | 52.8 MB | 1,467 MB/s | **5.4** |
| new (`69e0a29`, T1, 2,000 trips) | 14.3 MB | 396 MB/s | **1.46** |
| new (`69e0a29`, run D, 100,000 trips) | 11.0 MB | 306 MB/s | **1.12** |

**On the qualifying host** (WSL2, `de32cda`, v3 sidecar, 0.02° + major + traffic bounds) the disk rate was measured
inside the VM, on the VHDX (`benchmarks.multistate diskread`, O_DIRECT, 2,000 random reads at QD1):

| File | 256 KiB (seeds 52 / 53) | 40 KiB (seeds 52 / 53) |
|---|---:|---:|
| `snap.bin` | **458 / 469 MB/s** | 119 / 120 MB/s |
| `transit.bin` | 504 / 502 MB/s | 123 / 128 MB/s |

Budget: 0.5 x 463.7 (the `snap.bin` 256 KiB mean, measured the same way as on Windows) = **232 MB/s**.

| Run | physical bytes per trip | required at 27.78 trips/s | ÷ budget |
|---|---:|---:|---:|
| cold, 100,000 trips (VM device reads, whole run) | 1.95 MB | 54.0 MB/s | **0.23** |
| warm, 100,000 trips | 1.96 MB | 54.4 MB/s | **0.23** |
| cold, logical bytes (for comparison) | 1.77 MB | 49.3 MB/s | 0.21 |

**G8 passes on the qualifying host** (*estimate*: the cgroup's `io.stat` was not available, so physical bytes are the
VM's device counter, which includes the load phase and nothing else ran in the VM; physical ÷ logical = 1.10, as on
Linux CI, 1.07-1.09). The reads average 47 KiB, not 256 KiB; even at the 40 KiB rate (about 120 MB/s, budget 60 MB/s)
the required 54 MB/s fits, narrowly.

**Measured from `io.stat` (conforming run, section 11).** The disk rate was measured again before the run (256 KiB,
QD1, O_DIRECT on `snap.bin`: 445.8 / 455.4 MB/s, mean **451 MB/s**, budget **225.5 MB/s**). The cgroup's
`io.stat` over the routing phase gives:

| Run | physical bytes per trip (`io.stat`, routing phase) | required at 27.78 trips/s | ÷ budget |
|---|---:|---:|---:|
| conforming cold, 100,000 trips | 1.955 MB (195.50 GB, 4.08 M reads of 46.8 KiB) | 54.3 MB/s | **0.241** |
| conforming warm, 100,000 trips | 1.957 MB | 54.4 MB/s | **0.241** |

Physical ÷ logical = 1.093. **G8 passes, measured.**

On the Windows sidecar (0.05° free-flow bounds, v2) **G8 fails** on both kernels (*estimate*): 1.12x the budget on
the new kernel over the full 100,000 trips (the 2,000-trip sample overstates it, because a small sample warms the
cache less); 89 % of those bytes are `transit.bin` blocks of long trips.

## 10. Failures, exclusions and coverage gaps

Every trip is counted; none was dropped.

| Kind | Old kernel (run B) | New kernel (run D) | Cause (checked on the 2,000-trip sample) |
|---|---:|---:|---|
| no route between snapped endpoints | 964 (`SnapError: no route found`) | **993** (`NoRouteError`) | An endpoint is outside the main road network. On the sample, every such trip has an endpoint that cannot reach, or cannot be reached from, a Kansas City hub (`benchmarks/national/reach.py`). The monolithic oracle on a local clip of the source data (`benchmarks/national/fragments.py`) puts those endpoints in strongly connected components of 1-10 nodes: islands without a road link (Victoria BC, the San Juan Islands, Nantucket, Bowen Island, Alcatraz), private or one-way fragments. **Source-data fragments, not a tile bug.** The new kernel rejects them from `components.bin` before searching; its 993 are B's 964 plus 29 of B's state-limit trips |
| no drivable road within 2,000 m | 106 | 106 (same trips) | The endpoint does not snap. One sampled case (trip 1474, Memphis 35.0678, −89.9845) fails the same way in the oracle ("no drivable road near"), although the oracle graph's nearest node is 16.8 m away; the cause was not established |
| state limit (5,000,000 states) | 206 | **42** | Long trips (B: 190 long, 10 local, 6 regional; D: 42 long, 3,896-4,401 km great-circle). Of B's 206, 135 route on the new kernel and 29 are unreachable. **Not rush-hour trips:** their departure times are spread like those of all long trips (D's 42: 24 weekday outside 06-10 and 15-19, 6 weekday AM, 4 weekday PM, 8 weekend) |

Coverage gaps: the package covers the rectangle `-124.85,24.40,-66.88,49.39` only, so Alaska, Hawaii and the
territories are out of scope; ferries are not routable, so ferry-only islands are unreachable by design; traffic
is calibrated for Atlanta only and is free flow outside the 50 anchor boxes (section 3).

## 11. Qualifying (Linux cgroup) runs

**Host.** This machine's WSL2 VM, which the owner accepted as the qualifying Linux cgroup v2 host
([wsl-host.md](wsl-host.md)): **WSL2 VM on Hyper-V**, kernel `6.18.58.1-microsoft-standard-WSL2`, Ubuntu 24.04,
14 vCPUs and 24 GB for the VM, Python 3.12.3, glibc 2.39; data on ext4 inside `ext4.vhdx` on the same MSI M461 NVMe
SSD (reported with `--disk-label "NVMe SSD (MSI M461) via WSL2 VHDX"`). Code at `de32cda`, native library built in
the VM.

**Setup without sudo, and how it differs from wsl-host.md.** Sudo needs a password in this VM, so instead of a
delegated `/sys/fs/cgroup/opennav-measure` group each run is a systemd **user scope**:

```bash
systemd-run --user --scope -p MemoryMax=1000000000 -p MemorySwapMax=0 -p CPUQuota=200% -- \
  env MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500 python -m opennav tiles measure --meter cgroup-self \
  --engine native-tiles --package $N/package --pages $N/pages-v3 --trips $N/us-trips.csv --workers 2 \
  --worker-mode threads --thread-cache shared --cache-bytes 200000000 --chunk 500 --schedule od --cpus 2 \
  --memory-max 1000000000 --target-peak 1000000000 --require-bounds --disk-read-mb-s 544 --timeout 30000 \
  --disk-label "NVMe SSD (MSI M461) via WSL2 VHDX" --output ... --report ...
```

The script is [`benchmarks/national/wsl-g9.sh`](../benchmarks/national/wsl-g9.sh). The meter reads back `memory.max` 999,997,440,
`memory.swap.max` 0 and `cpu.max 200000 100000` and reports itself **qualifying** (`cgroup-self`; the scope holds
the launcher and the workload, so the launcher's memory is charged too). Differences from the wsl-host.md recipe:

- **CPU:** a 2-CPU quota (`cpu.max`), not a `cpuset` pin; user scopes do not get the cpuset controller.
- **Readahead** stays at WSL's default `read_ahead_kb=8192` (setting 128 needs root). wsl-host.md measured that this
  *adds* about 100 MB of library page cache to `memory.peak` on Atlanta, so the peaks below are conservative.
- **Cold** means every data file was dropped from the page cache with `posix_fadvise(DONTNEED)` (checked with
  `fincore`: 0 bytes cached), not `drop_caches`; libraries and Python modules may still be cached.
- **No `io.stat`:** the io controller is not delegated to user scopes, so the report cannot measure physical reads
  and `io_within_disk_budget` fails as "not measured". The VM-wide device counter (`/sys/block/sdd/stat`, read before
  and after each run; the VM ran nothing else) stands in, as context.

**Sidecar prepared in the VM.** A Windows-prepared sidecar is refused on Linux: `time_key` hashes the traffic hull,
and `np.exp` differs by 1 ulp in 70 of 1,440 values between the two C runtimes (#135). So the package (copied into
the VHDX, 1,220 s) got a Linux sidecar:

| Step | Command | Wall | Output |
|---|---|---:|---|
| direct v2 (#132) | `benchmarks.multistate prepare package pages-v2 --compact --workers 12 --bounds-cell 0.05 ...` | 1,592 s | pages 5.75 GB, details 2.84 GB, transit 6.20 GB, snap (v2 blocks) 13.25 GB |
| tighter bounds (#137) | `benchmarks.multistate bounds package pages-v2 --bounds-cell 0.02 --major-cell 0.001 --workers 12` | **39.6 s** | 531,226 groups, 18,523,386 arcs (1,898,012 with traffic deltas, in 4,137 tiles); `bounds.bin` 251.9 MB, `landmarks.bin` 34.0 MB (8) |
| components | `benchmarks.multistate components ... --workers 12` | 20 s | 84,127 weak components |
| snap v2 (#134) | `benchmarks.snap_v2 sidecar package pages-v2 pages --workers 12` | 296 s | redundant at this commit: `prepare --compact` already writes v2 snap blocks (same size) |
| v3 cores (#136) | `compact.upgrade_sidecar(store, pages, pages-v3)` | 236 s | cores 630.4 → **514.5 MB** (−18.4 %); `transit.bin` 6.08 GB; other files hard-linked |

The v3 sidecar is 28.2 GB. The bound graph is charged to the page budget, so the shared cache is 2 x 200 MB = 400 MB
(the loaded graph is the ledger's `overlay` line: **217 MB**).

### 2,000-trip samples (qualifying meter, cold, 1 GB)

| | v2, mmap pin | v3, mmap pin | **v3, `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500`** | v3, mmap pin, `OPENNAV_SUPER_TILES=32` |
|---|---:|---:|---:|---:|
| routed | 1,977 / 2,000 | same | same | same |
| route wall | 66.2 s | 53.3 s | **52.5 s** | 54.8 s |
| CPU per trip (thread CPU, all trips) | 25.9 ms | 23.8 ms | **23.2 ms** | 24.4 ms |
| latency p99 | 452 ms | 358 ms | 335 ms | 377 ms |
| **`memory.peak`** | 651.6 MB | 641.2 MB | **646.5 MB** | 641.4 MB |
| anon / file at the highest sample | 630.8 / 17.1 MB | 625.9 / 11.8 MB | 628.5 / 11.8 MB | 591.9 / 11.9 MB |
| ledger at peak / steady | −13.6 % / −3.6 % | −14.0 % / −7.8 % | −14.3 % / +1.7 % | −8.2 % / −4.8 % |
| logical bytes per trip | 4.57 MB | **3.88 MB** | 3.88 MB | 4.25 MB |
| VM device reads (whole run, incl. load) | 10.45 GB | 9.03 GB | 9.02 GB (4.51 MB/trip, 37.6 KiB per read) | 9.78 GB |
| CPUs used (of the 2-CPU quota) | 0.84 | 0.89 | 0.88 | 0.89 |

- **Identical outputs:** all four CSVs have SHA-256 `096466aa…13fd`, and the measured output hash `5adb6b07…` equals
  the Windows samples' (section 7): v2 = v3, either allocator, either supercell size, and Windows = Linux.
- **v3 vs v2:** −19 % wall, −8 % CPU, −15 % bytes per trip, same peak.
- **Allocator:** by the rule of multistate-results §14 (the setting that passes the ±15 % ledger rule at lower CPU,
  if at least about 150 MB of headroom remains), `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500`: −2.7 % CPU, +5 MB
  peak, 354 MB of headroom.
- **Supercells:** 32 tiles read 9.5 % more bytes than the default 256; the default stays.
- **Two threads use 0.84-0.89 CPUs.** The 2-CPU quota was never throttled (0 throttled periods), and each trip
  waits on reads from the VHDX (about 120 random reads of 38 KiB
  per trip); *hypothesis, not measured*: the route wall here is bound by read latency, not by CPU.

**The 206 state-limit trips of run B** (same scope, v3): **177 routed, 29 `NoRouteError`, 0 `SearchLimitError`**;
route wall 22.3 s, CPU 186.8 ms per trip, p99 913 ms, `memory.peak` 638.1 MB. With the 0.02 + major + traffic bounds
every one of them that is reachable routes under 5,000,000 states.

### 100,000 trips, cold and warm (qualifying meter, 1 GB)

`wsl-g9.sh full "MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500"`: the command above on all 100,000 trips, v3 sidecar.
Cold: every data file dropped from the page cache first; warm: right after cold.

| | **cold** | **warm** |
|---|---:|---:|
| meter | `linux-cgroup-v2`, **qualifying** (`cgroup-self` in a user scope) | same |
| limits read back | `memory.max` 999,997,440, `memory.swap.max` 0, `cpu.max 200000 100000` | same |
| routed | **98,901 / 100,000** | 98,901 / 100,000 |
| errors | `NoRouteError` 993, `SnapError` 106, **`SearchLimitError` 0** | same |
| **route wall** | **1,841.3 s** (total 1,846.3 s) | **1,719.8 s** (total 1,723.2 s) |
| latency mean / p50 / p95 / **p99** / max | 37.1 / 16.5 / 134.2 / **255.0** / 2,104 ms | 34.6 / 15.4 / 124.1 / **237.7** / 1,988 ms |
| CPU per trip, all trips (thread CPU) | 24.1 ms (p99 170.5) | 22.4 ms (p99 159.3) |
| CPU of the group / CPUs used | 2,425 s / 1.31 (10 throttled periods) | 2,254 s / 1.31 (0) |
| **`memory.peak`** | **779.6 MB** | **730.8 MB** |
| at the highest sample: anon / file | 710.3 / 63.1 MB | 725.7 / 0.3 MB |
| OOM kills / reclaim at the limit / swap | 0 / 0 / 0 | 0 / 0 / 0 |
| ledger at peak / steady | −15.6 % / **+7.0 %** (pass) | −18.2 % / **−1.5 %** (pass) |
| ledger lines at peak | bound graph (`overlay`) 216.6, pages 180.1, scratch 123.3, runtime 26.9 MB | scratch 117.6 MB, the rest the same |
| logical bytes per trip | **1.77 MB** (pages 0.77, transit 0.52, tile reads 0.22, details 0.18, snap 0.08) | 1.79 MB |
| VM device reads (whole run) | 194.5 GB, 1.95 MB/trip, 4.08 M reads (46.6 KiB each) | 195.7 GB, 1.96 MB/trip |
| balance (CPU max / mean) | 1.017 | 1.017 |
| output SHA-256 (measure) / CSV SHA-256 | `837dacb2…7d41d` / `1e7536b5…6c32` | identical |
| report checks failed | `io_within_disk_budget` only ("io.stat unreadable": not measured) | same |

- **Validation** (`validate_output`): 98,901 distinct successes, 0 implausible, 0 problems; scope **national**
  (1,050 cells, lat 24.40-49.42, lon −124.42 to −66.90, longest 4,585 km).
- **Same routes as Windows:** against run D (Windows, `69e0a29`, 0.05° bounds, v2), all 98,859 trips routed by both
  have identical distance and duration; the same 993 + 106 trips fail the same way; D's 42 state-limit trips route
  here. So routes are identical across the two OSes, the two sidecars and the kernel versions `69e0a29` → `de32cda`.
- **Warm is barely warmer.** The reader drops package pages after each read (`fadvise(DONTNEED)`, as designed for a
  1 GB group), so warm and cold read the same bytes from the device; warm saves library loads and a little time.
- **Why it is so much faster than the Windows runs:** the tighter bounds (#137) and v3 cores (#136). On the same
  first 2,000 trips, the Windows run on 0.05° free-flow bounds read 14.3 MB per trip; this sidecar reads 3.9 MB (and
  1.8 MB over the whole 100,000, as the shared cache warms). The Windows proxy was not rerun on this sidecar (a
  Windows sidecar needs its own preparation, #135).

**What this measurement is and is not.**
- It is the **owner-accepted qualifying host** (WSL2 VM on Hyper-V) with the **qualifying meter**: every G9 limit
  holds (100,000 trips cold and warm, route wall ≤ 3,600 s, `memory.peak` ≤ 1,000,000,000 B, swap 0, 0 OOM kills,
  failures counted, coverage gaps listed in section 10).
- It deviates from wsl-host.md's recipe in four stated ways (CPU quota instead of a cpuset pin, readahead 8192,
  cold by `fadvise`, no `io.stat`). Readahead 8192 makes the peak conservative. The conforming run below removes
  all four; nothing here was certified by CI.
- The host was shared during the runs (a game, other agents' sessions), so wall times may be pessimistic, not
  optimistic.



### Conforming run: the wsl-host.md recipe with no deviations (18 Dec 2026)

Same commit (`de32cda`; nothing that affects routing changed up to `52fe2b0`), the same v3 sidecar, trips and
settings as above (`--workers 2 --worker-mode threads --thread-cache shared --cache-bytes 200000000 --chunk 500
--schedule od --cpus 2 --memory-max 1000000000 --target-peak 1000000000 --require-bounds`, `MALLOC_ARENA_MAX=2
OPENNAV_MALLOC_TRIM=500`). The four deviations are removed:

| wsl-host.md item | User-scope runs above | This run |
|---|---|---|
| meter | `cgroup-self` in a systemd user scope | `--meter cgroup --cgroup-parent /sys/fs/cgroup/opennav-measure` (delegated group, launcher in `launcher/`) |
| CPU | `cpu.max` quota only | **cpuset pin `0-1`** plus `cpu.max 200000 100000` (read back) |
| readahead | 8192 | **`read_ahead_kb=128`** on `sdd` (the report reads back 128) |
| cold | `posix_fadvise(DONTNEED)` per file | **`sync; echo 3 > /proc/sys/vm/drop_caches`** (page cache 96 MB after it; `fincore`: 0 bytes of the sidecar cached) |
| physical reads (G8) | VM device counter | **the group's `io.stat`**, routing phase (io controller delegated) |

**Root** came from the Windows side with `wsl.exe -d Ubuntu-24.04 -u root` (owner-approved root setup inside the
distro), not `sudo`. It was used for the delegation, readahead and `drop_caches` only, and it ran once through
[`benchmarks/national/wsl-conform-root.sh`](../benchmarks/national/wsl-conform-root.sh). A helper,
[`wsl-dropctl.sh`](../benchmarks/national/wsl-dropctl.sh), ran in its own `wsl -u root` session. The run itself
is [`wsl-conform.sh`](../benchmarks/national/wsl-conform.sh), started with `NO_IDLE_WAIT=1`. The delegated group
was left in place.

| | **cold** | **warm** |
|---|---:|---:|
| meter | `linux-cgroup-v2`, **qualifying**, mode `create` | same |
| limits read back | `memory.max` 999,997,440, `memory.swap.max` 0, `cpu.max 200000 100000`, **`cpuset 0-1`**; no setup notes | same |
| routed | **98,901 / 100,000** | 98,901 / 100,000 |
| errors | `NoRouteError` 993, `SnapError` 106, **`SearchLimitError` 0** | same |
| **route wall** | **1,654.4 s** (total 1,657.5 s) | **1,622.3 s** (total 1,625.0 s) |
| latency mean / p50 / p95 / **p99** / max | 33.3 / 14.5 / 118.9 / **227.2** / 2,591 ms | 32.7 / 14.5 / 116.3 / **222.5** / 1,988 ms |
| CPU per trip, all trips (thread CPU) | 19.75 ms (p99 136.3) | 19.56 ms (p99 133.5) |
| CPU of the group / CPUs used / throttled periods | 1,983 s / 1.20 / 0 | 1,964 s / 1.21 / 0 |
| **`memory.peak`** | **724.4 MB** | **678.9 MB** |
| at the highest sample: anon / file | 670.9 / 34.6 MB | 672.3 / 4.2 MB |
| OOM kills / reclaim at the limit / swap | 0 / 0 / 0 (limit not binding) | 0 / 0 / 0 |
| ledger at peak / after warm-up | −16.7 % / **+12.8 %** (pass) | −16.8 % / **+6.9 %** (pass) |
| logical bytes per trip | 1.79 MB (pages 0.77, transit 0.53, tile reads 0.24, details 0.18, snap 0.08) | 1.79 MB |
| **physical reads (`io.stat`, routing)** | **195.50 GB, 1.955 MB/trip**, 4.08 M reads | **195.70 GB, 1.957 MB/trip** |
| G8: required / budget / ratio | 54.3 / 225.5 MB/s / **0.241** | 54.4 / 225.5 MB/s / **0.241** |
| balance (CPU max / mean) | 1.021 | 1.019 |
| output SHA-256 (measure) / CSV SHA-256 | `837dacb2…7d41d` / `1e7536b5…6632` | identical |
| report | **every check ok** (`io_within_disk_budget` included); "pass (qualifying cgroup v2 measurement)" | same |

- **Validation** (`validate_output` against the trips' first six columns): 98,901 distinct successes, 0 implausible,
  0 problems; scope **national** (1,050 cells, lat 24.40-49.42, lon −124.42 to −66.90, longest 4,585 km). The CSVs
  are byte-identical to the user-scope runs above (`1e7536b5…`; 0 of 100,000 rows differ), so the routes also match
  the Windows runs.
- **Compared with the user-scope runs**, `memory.peak` is 55 MB lower cold (724.4 vs 779.6) and 52 MB lower warm.
  Readahead 128 removes most of the file cache: 34.6 vs 63.1 MB at the highest sample. Route wall is 10 % lower cold
  (1,654 vs 1,841 s) and 6 % lower warm. Physical reads per trip are the same (1.955 vs 1.95 MB by the device
  counter), so the device counter used above was a fair stand-in.

**Host load (measured, not idle).** The owner asked for the runs to start without waiting for an idle host.
[`host-sampler.ps1`](../benchmarks/national/host-sampler.ps1) logged the Windows host every 30 s. It recorded total
CPU, the WSL VM's share (`vmmemWSL`) and the rest ("others", as a percentage of the 16 logical CPUs):

| Window | others: mean / median / p90 / max | WSL VM mean | game processes |
|---|---:|---:|---|
| cold (16:28:46-16:55:42) | 25.1 / 19.0 / 38 / 54 % | 9.1 % | none |
| warm (16:56:44-17:23:05) | 23.5 / 19.0 / 41 / 52 % | 9.2 % | `javaw` from 17:19:24 (the last 3.7 min) |

- **A second Hyper-V VM.** About 14 % of the host (some 2 CPUs) was taken all the time by a Hyper-V VM that is not
  the WSL VM (`vmmem` and its `vmwp`). `vmcompute` started it at boot on 17 Dec, and its owner is not visible
  without admin rights. The rest was Defender (`msmpeng`) scans, `node`, OneDrive and the T3 app.
- **The warm run's tail.** A game ran during the last 3.7 min of the warm run.
- **Effect on the results.** Contention can only lengthen wall time and latency. It cannot lower `memory.peak` or
  bytes per trip, so both runs' passes hold. The cold run had no game running.
- **Disk.** The VHDX is on the same NVMe as the host. The host's total disk rate was a mean of 124 / 122 MB/s during
  the cold and warm runs, against the run's own 118 / 121 MB/s by `io.stat`, and a 2-10 MB/s median / p90 in the
  48 min before them. So little disk traffic came from outside the run.

**Verdict.** On the owner-accepted qualifying host (WSL2 VM on Hyper-V) with the wsl-host.md recipe, **G9 passes**:
- 100,000 trips cold and warm;
- route wall 1,654 / 1,622 s, within 3,600 s;
- `memory.peak` 724.4 / 678.9 MB, within 1,000,000,000 B;
- swap 0 and 0 OOM kills;
- failures counted (1,099: 993 unreachable, 106 unsnappable, 0 state limit);
- coverage gaps listed in section 10.

**G8 passes**, measured from `io.stat` at 0.24 of the budget. **No recipe deviation remains.** Two caveats stay
stated: the host was shared during the runs, and nothing ran on CI.

## 12. What remains

1. **Done: the recipe deviations.** The conforming run (section 11, last subsection) follows wsl-host.md with no
   deviation. G9 and G8 both pass there, with G8 measured from `io.stat`. What stays stated is the shared host: a
   second Hyper-V VM took about 14 % of the host throughout, and a game ran for the warm run's last 3.7 min. A rerun
   on an idle host could only shorten the wall times.
2. **CI or a second host.** Nothing at national scale ran on Linux CI: the package (42.9 GB) and sidecar (28 GB)
   do not fit a hosted runner without moving them.
3. **#135.** Sidecars are tied to the OS that prepared them (`time_key`). The Windows proxy was therefore not rerun
   on the tighter bounds; a Windows run would need its own `prepare --compact` + `bounds` + v3 (about 35 min).
4. **Open data and model questions:**
   - 106 endpoints do not snap within 2 km.
   - 993 trips have an endpoint outside the main network (islands, fragments). These are counted failures by
     design.
   - The trip corpus includes Canadian and Mexican fringes of the bbox (section 5).
   - The traffic model outside Atlanta is uncalibrated (R4).

Data kept on this host:
- `C:\Users\walte\opennav-data\`:
  - `conus-2026-11-18.0` (12.5 GB parquet + manifest);
  - `conus-pkg` (42.9 GB);
  - `conus-pages` (v1, 67.2 GB);
  - `conus-pages-v2` and `conus-pages-v2s` (Windows v2, 14.8 GB of their own plus 13.3 GB snap v2);
  - `runs/` (every report and output CSV).
- In the VM: `~/opennav-data/national/` holds the package copy (42.9 GB) and the Linux `pages` (v2) and `pages-v3`
  sidecars (28.3 GB; v3 adds 6.1 GB of its own).


## 13. PRs from this step

| PR | Change | Merged |
|---|---|---|
| [#118](https://github.com/wojoe-444/OpenNav/pull/118) | up to 62 anchors (64-bit mask), `--anchors-file`, the 50-metro list | `da43410` |
| [#119](https://github.com/wojoe-444/OpenNav/pull/119) | streaming builder reads parquet without pre-buffering (driver OOM) | `4539017` |
| [#125](https://github.com/wojoe-444/OpenNav/pull/125) | measure: count workers that die without reporting | `b673354` |
| [#129](https://github.com/wojoe-444/OpenNav/pull/129) | measure: 8 KB-per-call leak in the Windows process memory reading | `9c40410` |
| [#134](https://github.com/wojoe-444/OpenNav/pull/134) | `snap_v2 sidecar`: keep `details.bin`, bounded write window | `bbd7421` |

Issue [#135](https://github.com/wojoe-444/OpenNav/issues/135): sidecars are not portable across OSes (`time_key`).

Tools added with this page:
- `benchmarks/national/evict.py`: pushes files out of the Windows file cache for a cold run, and takes disk counter
  snapshots.
- `reach.py`: classifies failed trips by reachability from a hub.
- `fragments.py`: checks endpoints against the monolithic oracle on a local clip.
- `wsl-g9.sh`: the WSL2 copy, prepare, sample and full steps of section 11.
- `wsl-conform.sh`, `wsl-conform-root.sh`, `wsl-dropctl.sh`: the conforming run of section 11 (root via
  `wsl -u root`).
- `host-sampler.ps1`: Windows host load every 30 s during a run.
