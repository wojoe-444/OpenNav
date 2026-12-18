# Measuring memory: Ledger, meters and `opennav tiles measure`

Work-plan step 5 of [national-tiles.md](national-tiles.md) (#56): the tooling behind gates G0, G6 and G9.
Code: `opennav/measure/` (standard library only), hooks in `opennav/tiles/{store,router,native}.py`.
Tests: `tests/test_measure.py`. CI: `.github/workflows/measure.yml`.

## What measures what

| Piece | Kind | Qualifies for a gate? |
|---|---|---|
| `Ledger` | in-process byte accounting of the design's budget lines (8.4), per process | no: a control loop and a cross-check |
| `CgroupMeter` | Linux cgroup v2 group with `memory.max`, `memory.swap.max=0`, `cpu.max` 2 CPUs (+ `cpuset` 0-1); reads `memory.peak`, `memory.events`, `memory.stat` (sampled split; end-of-run counters incl. `pgmajfault`, `pgfault`, file refaults, `pgscan`/`pgsteal`), `cpu.stat`, and `smaps_rollup` of every process at the steady reading (design 8.2's diagnostic SmapsMeter, `meter.steady.smaps`) | **yes** (when the limits read back as requested) |
| `JobObjectMeter` | **Windows proxy, not a cgroup.** Job Object with a committed-memory limit and a 2-CPU affinity (or hard rate) cap; reads `PeakJobMemoryUsed`, limit-hit notifications, CPU time | never |
| `ObserveMeter` (`--meter none`) | no limits; largest child RSS | never |

**Ledger lines** (`opennav/measure/ledger.py`): `runtime` (interpreter + imports, one OS reading after imports, before
data), `graph` / `cost_model` / `router` (monolith arrays), `skeleton`, `tile_cache` (TileCache: raw tiles + derived
weights, updated on every load/eviction), `pages` (native weighted pages + prepared LRU, updated at the router's own
peak points), `overlay` (lower-bound graph; the Rust copy is modelled as equal to the encoded size), `snap_index`
(snap ranks + spatial blocks; with v2 snap blocks also the native reader's directory and extents, 80 B a tile per
router, and the v2 snap entry list in `index`), `scratch` (native search state: `opennav_tiles_v2_scratch_bytes_v1`
reports the capacities of a thread's workspace after each query: labels, per-tile heaps, id maps, goal/start tables
and path; the line is that current value, which the next query's reset trims, and the ledger keeps the peak; the
router's `peak_scratch_bytes` is the high-water mark; plus the unpack buffer), `io_buffers`. Each line states its
basis (`os`, `nbytes`, `model`). Until review 2 WP-A the `scratch` line was a per-process high-water mark; see
[multistate-results.md](multistate-results.md) section 14 for what that changed in the steady comparison.
Off by default: components take `ledger=` or use `opennav.measure.activate()`; with neither, nothing changes.

**Ledger vs meter** (design 8.2: within 15 % after warm-up). After its last route each process stays alive and
the workload asks the meter for a reading (`steady.json` / `steady.ack` in the run directory). Compared:

* Windows: sum of process ledgers vs job commit (`JobMemory`). Both are private commit.
* Linux: sum of process ledgers (runtime line = `RssAnon`) vs cgroup `memory.stat anon`. **Deviation from 8.2**, which
  says anon + file_mapped. Measured on the CI runner: per-process RSS counts shared library pages once per process,
  but a cgroup charges each page at most once, and only if this group faulted it in first. A 3-process run read
  ledger 335 MB vs anon + file_mapped 111 MB. Our tiles and pages are read into private buffers (anon), so anon is the
  like-for-like figure. `file_mapped` and `file` are still reported.

The peak-vs-peak comparison is reported too. For the monolith it is meaningless: the peak is a load-time transient.

**Page cache (design 8.3).** A cgroup charges clean file pages to the group that first read them, so every byte of
`pages.bin`, `transit.bin`, `snap.bin`, `bounds.bin` and tile files a run reads stays in `memory.peak` until the
kernel reclaims it. All runtime reads of package files go through `opennav/tiles/fileio.py` `BoundedReader`
(`TileStore`, `PackedTileStore`, `SnapOrder`, `QueryPages` pages/transit/bounds, `SnapPages`): `posix_fadvise(RANDOM)`
at open (no readahead), one `pread` of exactly the requested range into a fresh buffer that the ledger already
counts, then `posix_fadvise(DONTNEED)` on the page-aligned range. The charged cache of package files is then bounded
by one read in flight (largest Atlanta page about 1-2 MB). Cost: a page read twice is read from disk twice.
`OPENNAV_FILE_CACHE=keep` turns it off for A/B runs; the report's `router_stats[].file_io` states the policy and
counts. **Windows and macOS: no-op** (no `posix_fadvise`; plain unbuffered seek + read, same bytes). On Windows that
is by design: the system file cache is not charged to the Job Object's committed memory that `JobObjectMeter`
reads. Not covered: Python modules and shared libraries (about 39 MB `file_mapped` + about 35 MB unmapped `.pyc`
and library reads on the CI runner, charged once per group).

**Batch scheduling (design 9.2/9.4, `opennav/measure/schedule.py`).** With `--workers N`, the default
`--schedule od` is a two-level OD-locality schedule, shared with `opennav.tiles.batch`:

1. *Order.* Origins are grouped into supercells of 256 consecutive package tiles (tiles are contiguous Morton
   ranges; `OPENNAV_SUPER_TILES=N` sets another size, 32 before WP-E). Inside a supercell, trips are sorted by the
   destination's Morton code, then origin tile and input index, so consecutive trips share destination pages and
   the cores between the two regions. The destination sweep alternates direction between supercells. Without a
   package, a 256 x 256 Morton cell groups origins. The report's `workload.schedule.super_tiles` is the size used.
   Why 256 and not a share of the package: [multistate-results.md](multistate-results.md) section 17.
2. *Dispatch.* The order is cut into 2N to 32 macro-blocks of equal estimated cost (`1 + great-circle km / 200`
   per trip). Worker w owns a contiguous range of blocks. Each piece comes from the front of the worker's current
   block. It holds at most `--chunk` trips, weighs at most `--chunk` average trips, and is guided: at most half the
   weight the worker still owns. A worker that runs out takes the last unstarted block of the worker with the most
   work left. If no block is unstarted, it takes the back half of that worker's current block.

`--schedule origin` is the previous schedule. Trips are sorted by the origin point's Morton code, each worker owns
a contiguous run, and an idle worker steals half of the largest run. `--schedule input` is the shared input-order
queue of fixed chunks. One piece is in flight per worker. Results are written back by trip index, so the output does
not depend on the schedule (CI checks the SHA-256 across all three). The report has `workload.schedule` (per worker:
pieces, stolen pieces and trips, blocks, estimated weight, CPU ms, distinct origin and destination tiles) and
`workload.balance` (route CPU seconds and page bytes read per worker, as max/mean).

**Dead workers and state limits.** A worker that exits without reporting (a native abort, e.g. a Rust allocation
refused at the Job Object or cgroup limit, kills the process without a Python exception) is detected by the
coordinator and listed in `workload.fatal` ("exited with code N without reporting"); its in-flight trips are
`not routed (worker failed)` rows, and the surviving worker steals the rest of its run. Before, the coordinator
waited on the result queue forever (seen on the Lower-48 package at a 1 GB limit). `--max-states N` sets the
router's per-query search state limit (default 5,000,000); a query over it is a counted `SearchLimitError`.

**Worker threads (`--worker-mode threads`, WP2.2; native-tiles only).** One process loads the store, the prepared
pages and the bound graph once, and each of the `--workers` threads routes with its own `thread_router()` (native
calls release the GIL). By default (`--thread-cache shared`) the threads share one page cache whose budget is
`--workers x --cache-bytes`: the same total as N processes, and the bound graph is charged once instead of N
times. `--thread-cache own` gives each thread its own cache of `--cache-bytes`. Results are written by trip index,
so the output is bitwise identical to process mode (tested; CI checks the SHA-256). In the report:
`workload.worker_mode`, `workload.threads` (cache budget, eviction order (`OPENNAV_PAGE_EVICTION`: `pages-first`,
the default, `lru` or `segmented`; [native/tiles.md](../native/tiles.md)), `duplicate_reads`), one ledger (one
process), per-trip CPU from `time.thread_time()`, and `file_io_routing` reported once under worker 0 (the counters
are per process). A thread that fails outside a trip (a `MemoryError`) is listed in `workload.fatal`; its
unfinished trips are `not routed` rows and the other threads take the rest of the schedule. A native abort ends the
whole process: the run then has no workload result, as for any crashed workload.

On Linux, thread mode needs one of two allocator settings. glibc gives each thread its own malloc arena, which keeps
freed large blocks (page reads) as anon memory that no ledger line can see. With glibc's defaults, G6 in thread
mode peaks about 13 MB higher and fails the ledger rule (steady −0.19 to −0.22; 2,000 trips −0.37).

* `MALLOC_MMAP_THRESHOLD_=131072`: blocks of 128 KiB and more go back to the OS when freed. Lowest peak; about
  8-10 % more CPU per trip than glibc's defaults.
* `MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500`: `malloc_trim(0)` after every 500 trips of the process and once
  before the steady reading (`OPENNAV_MALLOC_TRIM`: `off`, `steady`, or a trip count; a no-op without glibc). The
  ledger rule passes (−0.08 at 2,000 trips) at glibc-default CPU (7.5 % below the mmap pin), but the peak is that
  of glibc's defaults: on 2,000 Atlanta trips 35-45 MB (about 30 %) above the mmap-pinned peak. The trim's calls and seconds are in
  `workload.allocator_trim`.

Measurements: [multistate-results.md](multistate-results.md) sections 13 and 14.

**Denominators.** See the all-trips check below. `cpu_ms_all_trips` and `latency_ms_all_trips` cover every trip
with a result row, and `latency_ms` and `cpu_ms_per_route` cover routed trips. Each figure gives `trips` (its
denominator), mean, p50/p95/p99, max and `total_s`.

**Coordinator memory.** Trips and results are held in flat arrays (`TripTable`, `ResultTable` in
`opennav/measure/workload.py`, about 60 + 33 B per trip, against about 400 + 200 B of Python tuples before). The
`io_buffers` ledger line counts their exact array bytes. The output CSV and its SHA-256 are streamed from those
arrays in input order.

## Run it

`measure` launches the workload (`python -m opennav.measure.workload`) inside the meter. The launcher itself stays
outside the group (it imports only the standard library). `--workers N` (N > 1) is batch mode: a numpy-free
coordinator hands chunks of trips to N worker processes and writes results by trip index (the output hash is
identical for 1 and 2 workers, tested). Trips use the `opennav batch` input CSV. `--make-trips N` samples them,
seeded, from the graph or package node coordinates before the meter starts. The JSON report holds: commit (+ dirty
flag), hashed host id, OS/kernel, CPU, RAM/swap, disk class (Windows `Get-PhysicalDisk`, Linux
`/sys/block/*/queue/rotational`), limits requested and read back, peak, OOM kills / limit hits, CPU seconds,
per-route latency, error kinds (`NoRouteError`: both points snapped but no route connects them, counted apart from
`SnapError`, a point with no admissible road; before review 2 WP-A both were `SnapError`), the per-process ledger
with its split at the peak, and both ledger-vs-meter comparisons. Exit status: 0 = every check passed, 1 = a check failed, 2 = usage or setup error.

**Windows** (PowerShell; enforced by a Job Object; proxy evidence only):

```powershell
$env:PATH = "$HOME\.cargo\bin;$env:PATH"
cargo build --offline --release --lib --manifest-path native/Cargo.toml --target-dir native/target/measure
$env:OPENNAV_TILE_LIBRARY = "$PWD\native\target\measure\release\opennav_shortcuts.dll"
python -m benchmarks.native_tiles_atlanta build  $env:TEMP\atl64 --rows 100 --seed 52     # 64 tiles + trips.csv
python -m benchmarks.native_tiles_atlanta prepare $env:TEMP\atl64 --pages $env:TEMP\atl64-pages --fine-bounds --snap-index --transit-core --compact
# --compact: the compact (v2) sidecar CI measures since WP-D (#132); without it, the v1 sidecar of earlier runs (results: multistate-results.md section 15)
# G0: monolith load + 100 routes
opennav tiles measure --engine monolith --graph "$env:APPDATA\opennav\regions\atlanta\graph.pkl" `
  --trips $env:TEMP\atl64\trips.csv --limit 100 --memory-max 2000000000 --report g0.json
# G6 proxy: 64 tiles, batch mode, 2 workers, 350 MB limit
opennav tiles measure --engine native-tiles --package $env:TEMP\atl64 --pages $env:TEMP\atl64-pages `
  --trips $env:TEMP\atl64\trips.csv --workers 2 --chunk 10 --cache-bytes 32000000 `
  --memory-max 350000000 --target-peak 350000000 --report g6.json
```

**Linux** (cgroup v2, kernel >= 5.19 for `memory.peak`). The meter creates a child group, so it needs a delegated
subtree that the user owns, or root. With root via `sudo`, the workload drops back to `SUDO_UID`. Delegation as in CI:

```bash
D=/sys/fs/cgroup/opennav-measure
sudo mkdir -p $D/launcher
for c in memory cpu cpuset; do echo +$c | sudo tee /sys/fs/cgroup/cgroup.subtree_control; done
sudo chown -R "$(id -u):$(id -g)" $D
for c in memory cpu cpuset; do echo +$c > $D/cgroup.subtree_control; done
echo $$ | sudo tee $D/launcher/cgroup.procs              # this shell moves into the subtree
sync; echo 3 | sudo tee /proc/sys/vm/drop_caches          # cold: file cache gets charged to the measured group
opennav tiles measure --meter cgroup --cgroup-parent $D --engine native-tiles --package atl64 --pages atl64-pages \
  --trips atl64/trips.csv --workers 2 --chunk 10 --cache-bytes 32000000 \
  --memory-max 350000000 --target-peak 350000000 --report g6.json
```

Alternative without delegation: `sudo systemd-run --scope -p MemoryMax=350000000 -p MemorySwapMax=0 -p
AllowedCPUs=0-1 -p CPUQuota=200% python -m opennav.measure --meter cgroup-self ...`. This measures the scope it
runs in and adds the launcher's few MB, which the report includes. The `Measure` workflow runs the Atlanta
measurement on `workflow_dispatch` or when a PR gets the `measure-atlanta` label.

### Reading a report

* `gate_evidence` says `pass (qualifying cgroup v2 measurement)` only for a cgroup run in which every check passed.
  A Job Object run says `proxy evidence only, not a gate pass`.
* `meter.limit_binding`: `memory.peak` reached the cap and the kernel reclaimed (`memory.events max` grew). The run
  then fits under the cap, but the peak is the cap, not the demand. Since #113 this fails the check
  `limit_not_binding`, so such a run cannot pass a peak gate. Look at `max_sampled_anon` and rerun with a higher cap.
* Windows: after a limit hit, `PeakJobMemoryUsed` includes the rejected request, so it can exceed the limit.
  Measured on Windows 11 with a 150 MB limit: one rejected 10 MB request gave a peak of ~160 MB.
* Windows CPU time per route has 15.6 ms resolution (`process_time`), so its p50 reads 31.25 ms.
* `per_trip` is CPU per trip over **all** trips, failures included. The workload's `cpu_ms_per_route` and
  `latency_ms` average routed trips only, which flatters a run with failures: a search that exhausts its component
  and fails is the expensive kind. Sources, in order:
  1. `cpu_ms_all_trips` (or `cpu_ms_per_trip`) from the workload, whose `trips` must equal the run's trips. The
     workload reports it for every engine (with `latency_ms_all_trips`): routed trips, failed trips and malformed
     rows (cost 0). A trip a crashed worker never returned has no figure, so the count falls short and the check
     fails;
  2. the routed-only figures, when every trip routed;
  3. the sum of the workers' routing CPU (`route_cpu_s`) divided by all trips.

  With none of these, the check `all_trips_denominators` fails.
* `state_limit_not_hit` fails on any `SearchLimitError`. `--max-states` sets the limit (router default 5,000,000).
  A trip over the limit is a capacity failure, not "no route".
* `bounds`: whether each worker loaded the lower-bound graph (`router_stats[].prepared.bound_bytes > 0`).
  `QueryPages` skips `bounds.bin` without an error when the file is larger than the page budget, and long trips then
  cost several times more CPU. `--require-bounds` turns this into the failing check `bounds_loaded`.
* `physical_io` (G8): bytes and requests the cgroup read from block devices (`io.stat`, so page-cache hits are not
  in it). `io.stat` exists only when the `io` controller is enabled for the delegated subtree
  (`echo +io > $D/cgroup.subtree_control`); without it the report says so.
  - **Routing phase.** With the cgroup meter, the workload hands over once every engine is loaded and before the
    first route (`route_start.json` / `route_start.ack`, like the steady reading). The meter reads `io.stat` then
    and again at the steady reading after the last route. `routing_read_bytes` is the difference, and
    `load_read_bytes` is the rest of the run: libraries, the graph, `bounds.bin`, the snap index. When there is
    no routing-phase reading, the whole run's bytes are used instead. That is an upper bound, and `basis` says so.
  - **G8 is evaluated at the required throughput** (design section 12; owner decision on #123):
    `bytes_per_trip` (physical, routing phase, divided by **all** trips) x `--target-trips-per-s` (default
    100,000 / 3,600 s = 27.78) = `required_mb_per_s`. With `--disk-read-mb-s R` (from
    `python -m benchmarks.multistate diskread FILE`: O_DIRECT on Linux, `FILE_FLAG_NO_BUFFERING` on Windows,
    `F_NOCACHE` on macOS, 256 KiB random reads at QD1), the check `io_within_disk_budget` requires
    `required_mb_per_s` <= `budget_mb_per_s` = `--max-io-fraction` (default 0.5) x R. `ratio` is required ÷ budget.
  - `burst_mb_per_s` (bytes ÷ routing wall time) is **context only**. A kernel that routes 100 trips in 1.3 s
    reads at several hundred MB/s while it runs. That is not what G8 limits, and it must not fail G8. Until #123
    the check compared this burst rate with the budget, so every Atlanta G6 run failed it (370 MB/s vs 268).
  - `logical` holds the package-file bytes the routing processes asked for after load: every `BoundedReader` read
    (`router_stats[].file_io_routing`), and of it `page_bytes`, the prepared pages + transit chunks (the
    `page_bytes_read` of `balance`). `physical_over_logical` and `physical_over_page_bytes` compare them with the
    routing-phase physical bytes. See "Open: physical vs logical reads" below.
  - `device_io` is the same delta read from the data disk's `/sys/dev/block/M:m/stat`. It covers every process on
    that device, so it is context, not the figure.
* Ledger lines `index` and `path_check`:
  - `index` is the parsed manifest's Python objects beyond the manifest file size (which `skeleton` counts), plus
    the native page index lists. Both are measured once with `getsizeof`.
  - `path_check` now also gauges `PathGuard`'s per-tile transition-key sets, on top of the tiles it reads.
* Worst-case trips: `python -m benchmarks.multistate stress PKG OUT.csv` writes three kinds:
  - `coast`: farthest west x farthest east nodes of the main road component;
  - `island_out`: the origin is on a small component disconnected from the main one;
  - `island_in`: the reverse of `island_out`. Its search can exhaust the main component before it fails.

  The `Measure` workflow runs them on the 64-tile cut as a non-gate run (`stress-linux.json`).
* Job notifications are asynchronous. The meter waits up to 3 s for the job's `active_process_zero` before it
  counts limit hits. Before this fix, 3 of 15 over-limit probes reported 0 hits; after it, 0 of 25 did. The Windows
  runs below predate the fix, but they cannot have hit their limits: their peaks were 292 MB against 350 MB and
  1,047 MB against 2,000 MB, and they exited 0.

## Measured on Atlanta

The WSL2 VM on this dev machine is the qualifying Linux host for G9 (owner decision, 17 Dec 2026). Its setup, an
Atlanta G6 check at `8d19bb5` (pass at 308-310 MB, **after setting `read_ahead_kb=128`**; WSL2's default 8 MB
readahead adds about 100 MB of library page cache) and the G9 commands are in [wsl-host.md](wsl-host.md).

The two hosts used **different Atlanta builds**. Windows used the local build of 11 Dec 2026 (1,010,903 directed
edges, 435,503 nodes). The Linux job downloaded Overture afresh (1,014,785 edges, 437,087 nodes). Each host sampled
its own 100 trips (seed 52, `native_tiles_atlanta` corpus, distinct minutes from 08:15). Compare within a host only.

Hosts:
* **Windows dev host**: AMD Ryzen 5 7235HS, 8 logical CPUs, 16.8 GB RAM, Windows 11 (10.0.26300), NVMe SSD
  (Micron). Shared with three other agents during the runs (average CPU use 0.2-0.3 of the 2 allowed), so its wall
  latencies are pessimistic. Job Object: memory limit + affinity mask 0x3. Commits `5b77fde` / `179f58a` (same
  Windows code path).
* **Linux CI**: GitHub-hosted `ubuntu-latest`, 4 vCPU AMD EPYC 7763, 16.8 GB RAM, kernel 7.0.0-1020-azure, 3 GB
  swapfile present but `memory.swap.max=0` read back, virtual NVMe ("MSFT NVMe Accelerator"; the class is the
  backing class, not measured throughput). Cgroup: `memory.max` as stated, `cpu.max 200000 100000`, `cpuset 0-1`,
  page cache dropped before each run. Run 50018207479, commit `e45c9eb`.

### G0: monolithic engine (one process: `Engine` load from `graph.pkl` + 100 routes via `route_summary`)

| | Windows (Job Object, 2 GB limit) | Linux (cgroup, 2 GB limit) |
|---|---:|---:|
| routed / trips | 98 / 100 (row 26 unreachable; row 93 no road near) | 99 / 100 (row 92 unreachable) |
| load | 123.4 s (57.0 s in an earlier run; host contended) | 10.0 s |
| resident after load + first route, minus post-import baseline | **595 B/edge** (commit), 587 B/edge (working set) | **778 B/edge** (`RssAnon`), 781 B/edge (RSS) |
| peak | 1,047.0 MB job commit, **reached inside `Engine.load`** (695 MB after the first route) | `memory.peak` **1,235.1 MB** (anon 991 MB + file cache 231 MB); 842 MB anon after warm-up |
| per-route latency, wall: mean / p50 / p95 / p99 | 2,409 / 2,228 / 3,681 / 6,038 ms | 239 / 232 / 243 / 876 ms |
| per-route CPU: mean | 624 ms | 238 ms |
| OOM / limit hits | 0 | 0 (`oom_kill` 0, swap 0) |
| ledger vs meter after warm-up | -15.6 % (587 vs 696 MB) | -34.9 % (549 vs 842 MB) |

* **590 B/edge reproduced on Windows** (595 / 587). The design's figure came from the same host class. **Not
  reproduced on Linux**: 778 B/edge anon. Partly explained (measured on Linux CI runs 50030214388 at `265747a` and
  50032499124 at `6e9c678`, same result):
  the same G0 with glibc's mmap threshold pinned (`MALLOC_MMAP_THRESHOLD_=131072 MALLOC_TRIM_THRESHOLD_=131072`, so
  large freed blocks return to the OS) reads **724-725 B/edge** vs 778-779 B/edge in the default run of the same job. So
  about 55 B/edge is glibc retaining freed memory after the load transient (VmHWM 1,059 MB) and the first route
  (+96 MB by default, +47 MB pinned). After load and before any route it is 683 vs 678 B/edge, so the allocator
  setting barely matters there. The remaining ~130 B/edge vs Windows is **not explained**. Commit is not RSS; the
  different Overture build (+0.4 % edges) is too small. It was not pursued further.
* The monolith ledger counts numpy arrays only. Python objects (strings, dicts, ban sets), the cKDTree internals
  (modelled) and per-query CSR scratch are missing, so it fails the 15 % rule on both hosts. That is expected: the
  monolith is not a ledger-accounted engine. G0 records its peak, B/edge and latency. The 15 % rule belongs to
  G6 (and G9), not G0. Since #123 `measure` reports the comparison for `--engine monolith` but does not check it:
  `ledger_rule.applied` is false, with the reason, and `gate_evidence` says "ledger rule not checked". Every other
  check still applies, and the CI job now fails when G0 fails one. The tile engines keep the rule as a check.
* The Windows wall latency is about 3.6x its CPU time (contended host). On Linux wall ≈ CPU.

### Lean runtime and OD scheduling (review WP2): Windows proxy, before and after

These are Windows Job Object figures, **not qualifying**. The host was an 8-core laptop shared with other jobs, and
each configuration ran once. "Before" is the parent commit, run from its own checkout; "after" is this change.
Settings were 2 workers and `OPENBLAS_NUM_THREADS=1`, as the meter sets it. The same native library was used for
both, and every output below has the same SHA-256 within its corpus.

Import, one process (`TileStore` + `NativeTileRouter`, five runs each): working set fell from 89-94 MB to 31 MB,
private commit from 94-100 MB to 54 MB, and module count from 862 to 230 (pyarrow, scipy and requests are gone).
Import time fell from 11-19 s to 1.6-2.8 s, though that figure is noisy on this host.

| | Atlanta 64 tiles, G6 corpus (100 trips, chunk 10, 32 MB cache) | multi-state 1,667 tiles, first 600 G7a trips (chunk 50, 200 MB cache) |
|---|---:|---:|
| peak job commit, before (`origin`) | 319.6 MB | 785.5 MB |
| peak job commit, after: `od` / `origin` / `input` | 217.8 / 216.7 / 216.6 MB | 682.2 / 676.2 / 688.4 MB |
| ledger `runtime` line per worker, before / after | 95.0 / 55.7 MB | 94.9 / 55.7 MB |
| page + transit bytes read, after: `od` / `origin` / `input` | 261 / 253 / 323 MB | 2,802 / 2,785 / 3,852 MB |
| route CPU max ÷ mean, after: `od` / `origin` / `input` | 1.004 / 1.046 / 1.000 | **1.002** / 1.045 / 1.085 |
| page bytes max ÷ mean, after: `od` / `origin` / `input` | 1.035 / 1.007 / 1.009 | **1.010** / 1.071 / 1.082 |
| route wall, after: `od` / `origin` / `input` | 15.4 / 15.2 / 14.4 s | 139 / 143 / 161 s |

What this shows:

* **Memory.** Dropping pyarrow and scipy from the worker saves about 39 MB of private commit per worker on Windows.
  Peak job commit fell by 102 MB on Atlanta and by 97-109 MB on the multi-state run, both with 2 workers.
* **Scheduling.** `od` reads the same bytes as `origin` (+0.6 % on the multi-state corpus, +3 % on the
  100-trip Atlanta corpus). Both read 27 % fewer than `input`. So the two-level order did not cut bytes beyond
  origin sorting at this size: per-worker caches of 200 MB already hold a worker's origin region. What `od`
  improved is balance on the multi-state corpus: CPU max ÷ mean went from 1.045 to 1.002 and page bytes from
  1.071 to 1.010. That came from cost-weighted blocks and block stealing. On Atlanta's 100 trips, balance is
  decided by a few costly trips and is noise.
* **Package metadata.** `TileStore` retains 203 B a tile against 1,106 B before: about 2 MB instead of 11.6 MB per
  process at 10,500 tiles. On the multi-state package (1,667 tiles, warm cache), opening took a median 343 ms
  against 816 ms before.
* **Coordinator.** At 100,000 trips (tracemalloc), trips take 5.1 MB against 43.6 MB, and results 3.5 MB against
  22.4 MB. The old `io_buffers` line used a shallow `getsizeof` and counted about 9 MB of the 43.6.

**Linux, qualifying (CI `measure-atlanta`, cgroup v2, G6 command, 2 workers, 100 trips).** The run with this
change was 50191895125. The comparison is the same job, same day and same runner type, on the parent code plus
the WP4 measurement changes (run 50192039319). Output SHA-256 was `46f239fd…` in both.

| | parent (3 G6 runs) | this change (3 G6 runs) |
|---|---:|---:|
| `memory.peak` | 309.2-310.4 MB | **135.8-138.5 MB** |
| anon / file / file_mapped at the highest sample | 230 / 74.5 / 37.7 MB | 130 / 3.5-4.0 / 1.1 MB |
| `pgmajfault` | 897-919 | 47-50 |
| ledger vs anon after warm-up | -2.8 to -3.2 % | -5.1 to -6.3 % |
| route CPU per worker | 1.11-1.15 s | 0.81-0.90 s |

The drop is the libraries: pyarrow and scipy are no longer loaded, so their anonymous memory and the about 70 MB
of shared-object pages the group faulted in are gone. Not measured here: the national package.

### G6 after page-cache bounding and origin scheduling (#113)

Linux CI, GitHub-hosted `ubuntu-latest`. This was **a different runner type from #109's**: 4 vCPU Intel Xeon 6975P-C,
16.5 GB RAM, kernel 7.0.0-1021-aws, glibc 2.43, disk class `ssd` (dm-0, virtual). Cgroup v2 with `cpu.max 200000
100000`, `cpuset 0-1`, `memory.swap.max 0`, page cache dropped before each run. **Run 50032499124, commit
`6e9c678`.** Compare within this table only: its "before" column is the in-job baseline. Same command as before: 64 tiles, 2 workers, `--chunk 10`, `--cache-bytes 32000000`, 100 trips. The
"before" column comes from the same job with `OPENNAV_FILE_CACHE=keep --schedule input`, which is the pre-#113
behaviour, at a 1 GB cap.

| | 350 MB cap, 3 runs | 1 GB cap, 1 run | before (same job), 1 GB cap |
|---|---:|---:|---:|
| routed / trips | 99 / 100 each (row 92 unreachable) | 99 / 100 | 99 / 100 |
| `memory.peak` | **280.9 / 282.2 / 282.1 MB** | **281.7 MB** | 419.0 MB |
| at the highest sample: anon / file (of which file_mapped) | 200.3 / 75.0 (39.1) MB; 202.5 / 74.4 (38.6); 203.1 / 73.9 (38.7) | 202.5 / 73.8 (38.9) MB | 203.5 / 210.3 (38.9) MB |
| `memory.events max` (reclaim at the cap) / binding | **0 / no**, each run | 0 / no | 0 / no |
| `oom_kill`, swap | 0, 0 | 0, 0 | 0, 0 |
| `pgmajfault` (whole run) | 667 / 662 / 664 | 670 | 668 |
| ledger vs `anon` after warm-up | **-3.4 / -4.5 / -4.8 %** | -4.5 % | -4.4 % |
| ledger `scratch` line (sum of 2 workers) | 4.9 MB | same | same |
| route phase wall / per-route p50, p95 | 1.44-1.46 s / 14-15 ms, 82-84 ms | 1.48 s / 15 ms, 84 ms | 1.62 s / 16 ms, 103 ms |
| route CPU per worker (s) / max ÷ mean | 0.66 + 0.96 / **1.18** | 0.66 + 0.95 / 1.18 | 1.21 + 1.54 / 1.12 |
| page + transit bytes read per worker | 167 + 522 MB (max ÷ mean 1.52) | same | 1,052 + 1,226 MB |
| trips / pieces / stolen trips, worker 0 and 1 | 45 / 5 / 0 and 55 / 11 / 5 | same | 60 / 6 / 0 and 40 / 4 / 0 |
| distinct origin tiles per worker / shared | 22 and 29 / 0 shared | same | 40 and 30 / 20 shared |
| gate evidence | `pass (qualifying cgroup v2 measurement)` | pass | FAIL: peak_within_target |

Output SHA-256 of the CSV is `45b706df…c0ca7` for **all five runs**, equal to #109's runs (determinism). An
intermediate run (50030214388, commit `265747a`, fixed 10-trip chunks, no guided tail) gave the same peaks
(280.5-281.4 MB, 0 reclaim). Its balance was worse: route CPU 0.58 + 1.21 s (max ÷ mean 1.35), 0 trips stolen,
because the costly trips sat in one worker's last fixed chunk. That is why pieces are now guided.

**G6 verdict (Linux CI, qualifying): met on this run.** `memory.peak` was 281-282 MB, at most 282.2 MB against the
350 MB target. That is the same with the 1 GB cap, and there was no reclaim at either cap, so the cap was not the
binding limit. `oom_kill` was 0 and the ledger was within 5 % after warm-up. The page-cache share fell from 210 MB to
74 MB, of which 39 MB is mapped libraries. What it does not show: the Windows proxy was not re-measured (its file
reads are a no-op change; its schedule changed). Atlanta is 1.0 M edges and 100 trips. The worker balance is
1.18 max ÷ mean of CPU at this size; with 100 trips a few costly trips decide it.

### G6 before #113: Atlanta as 64 tiles, batch mode, 2 workers (`NativeTileRouter`, prepared pages with transit cores, 32 MB cache per worker)

| | Windows (Job Object), 3 runs, 350 MB limit | Linux (cgroup), 3 runs, 350 MB limit | Linux (cgroup), 1 run, 1 GB limit |
|---|---:|---:|---:|
| routed / trips | 98 / 100 each (rows 26, 93) | 99 / 100 each (row 92) | 99 / 100 |
| peak (meter) | **291.3 / 291.7 / 291.7 MB** job commit | **350.0 MB** `memory.peak` = the cap; reclaim events 327 / 327 / 321 | **416.0 MB** `memory.peak` |
| of which anon (largest sample) | (commit is private: all of it) | 201.3 / 199.1 / 201.0 MB | 201.1 MB anon + 210.1 MB file cache |
| OOM kills / limit hits | 0 / 0 | 0 (swap 0) | 0 |
| ledger vs meter after warm-up | -6.5 / -6.6 / -6.7 % | -6.6 / -5.1 / -5.1 % | -6.6 % |
| ledger split (sum of 3 processes) | runtime 198 MB (coordinator 12 + 2 × 93), pages 44, snap_index 23, overlay 8 MB | runtime 116 MB (coordinator 8 + 2 × 54), pages 44, snap_index 23, overlay 8 MB | same |
| route phase wall / per-route p50, p95 | 12.4-16.2 s / 167-225 ms, 573-903 ms | 2.6 s / 33 ms, 152-155 ms | 2.6 s / 32 ms, 152 ms |
| output identical across runs | yes (SHA-256 equal) | yes, including the 1 GB run | |

**G6 verdict before #113, stated plainly:**

* Windows (proxy, not qualifying): peak 292 MB of job commit, no limit hits, ledger within 7 %. This shows the
  accounting works; it is not a gate pass.
* Linux, qualifying meter: with a 350 MB hard cap the batch completes with 0 OOM kills and identical output, and
  the ledger is within 7 % after warm-up. **But the peak is the cap**: the cgroup reclaimed page cache about 325
  times per run. With a 1 GB cap the same run peaks at **416 MB**: 201 MB anon plus ~210 MB page cache from reading
  `pages.bin`, `transit.bin`, snap blocks and Python libraries after the cache drop. So **G6 as written (`memory.peak`
  <= 350 MB) is not met** by the current code. What is met: completion under an enforced 350 MB cap, `oom_kill == 0`,
  and ledger within 15 %. The gap is the page-cache bound the design requires (8.3: `posix_fadvise(DONTNEED)` /
  `MADV_DONTNEED` on eviction, or `pread` into ledger-owned buffers with no readahead accumulation). It is not
  implemented: tiles and pages are read with ordinary buffered reads. That is the next change before G6 can be
  claimed, and the owner should decide whether "completes under the cap" is an acceptable reading of G6.
* Load imbalance seen on Windows: with 22 MB page budgets, one worker read 627 MB of logical pages and the other 172
  MB on the same 100 trips. Origin-tile ordering of chunks (design 9.2) is not implemented; the coordinator uses
  input order.

### G6 / G8 on Linux CI at #123 (run 50195890435, commit `79174a0`)

GitHub-hosted `ubuntu-latest`: AMD EPYC 9V74, kernel 7.0.0-1024-azure, 16.8 GB RAM, virtual NVMe (`MSFT NVMe
Accelerator`), `read_ahead_kb` 128. Disk (`diskread`, O_DIRECT, 256 KiB, QD1, 2,000 reads): **521.0 MB/s**, p50
0.36 ms, p99 2.86 ms. G8 budget 0.5 x 521.0 = 260.5 MB/s at 27.78 trips/s. Output SHA-256 equal across all six
G6 variants.

| | G6 x3 (350 MB) | G6, 1 GB | malloc A/B (350 MB) | stress (1 GB) | before (cache kept, input order, 1 GB) |
|---|---:|---:|---:|---:|---:|
| `memory.peak` | **311.5 / 309.6 / 311.6 MB** | 311.4 MB | 303.8 MB | 293.2 MB | 493.3 MB |
| reclaim / oom | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| ledger vs anon after warm-up | -2.8 / -2.5 / -3.0 % | -2.8 % | +0.1 % | +4.2 % | -2.8 % |
| routed / trips | 99 / 100 | 99 / 100 | 99 / 100 | 20 / 40 | 99 / 100 |
| CPU per trip, all trips: mean | 16.6 / 16.9 / 16.8 ms | 16.6 ms | 18.9 ms | 22.3 ms | 16.1 ms |
| physical bytes per trip (routing) | 4.14 / 4.14 / 4.11 MB | 4.13 MB | 4.13 MB | 9.08 MB | 1.81 MB |
| G8 required ÷ budget | **0.44** (115 MB/s) | 0.44 | 0.44 | 0.97 (252 MB/s) | 0.19 |
| burst MB/s (context) | 263 / 317 / 234 | 320 | 279 | 437 | 178 |
| gate evidence | pass | pass | pass | pass (not a gate run) | FAIL `peak_within_target` |

* G6 peaks are higher than at `6e9c678` (281-282 MB) because of the runtime path check (#116, about 29 MB anon;
  wsl-host.md).
* glibc `MALLOC_MMAP_THRESHOLD_=131072` saves about 7 MB of anon at G6 (223 vs 229-230 MB) and costs about 13 %
  CPU (18.9 vs 16.6-16.9 ms/trip). In G0 it gives 790.6 vs 845.4 MB anon after warm-up, and a peak of 1,195.0 vs
  1,233.7 MB.
* Stress: all 20 coast trips (48-66 km, the widest pairs of the 64-tile Atlanta cut) route; all 20 island trips
  fail as `SnapError: no route found`. At 9.1 MB per trip they need 0.97 of the G8 budget. These are 40
  adversarial trips, not the G8 mix, but long trips read a lot of package bytes.
* G0 (monolith, 2 GB cap): peak 1,233.7 MB, 845.4 MB anon after warm-up, CPU 201.6 ms/trip over all 100 trips.
  Load reads 235 MB (`graph.pkl`); routing reads 0.8 MB. The ledger is -35.1 %, reported but not checked.

## Open: physical vs logical reads (for the kernel / I/O work)

**Before the routing-phase split.** On CI run 50192039319 (`36fcba4`), Atlanta G6 read about 487 MB physical
(whole run) per 100 trips. That was about 2.0x the 241.7 MB of `page_bytes_read` (prepared pages + transit chunks).
It looked like readahead or alignment amplification under `fadvise(DONTNEED)`.

**Measured with the split (#123, run 50195890435, `79174a0`, `read_ahead_kb` 128 on the data and library disk):
it is not amplification.** Figures per run of the 4 G6 runs that use the default page-cache and scheduling
policies (3 at 350 MB, 1 at 1 GB):

| | bytes |
|---|---:|
| physical, whole run (io.stat) | 487.2-490.0 MB |
| physical, load (libraries, Python modules, `bounds.bin`, snap index; before the first route) | 75.5-76.2 MB |
| physical, routing phase | 410.9-414.1 MB |
| logical, routing phase: every package-file `pread` (`file_io_routing`, 2 workers) | 405.3-407.2 MB |
| of which prepared pages + transit chunks (`page_bytes_read`) | 242.2-244.0 MB |

Physical ÷ logical in the routing phase is **1.014-1.017**: what the kernel reads is what `BoundedReader` asks for,
plus 4 KiB rounding. The apparent 2x had two causes:

* load-time reads in the whole-run figure (about 76 MB);
* package reads outside `page_bytes_read`: about 163 MB, or 40 % of the routing phase's reads. These are snap
  blocks, the tiles that the runtime path check (#116) reads through its own tile cache, and other `BoundedReader`
  reads.

The stress trips show the same 1.006. The 40 coast and island trips read 361 MB of package files, of which only
105 MB are pages + transit.

**Open item for the kernel / I/O work:** the reads outside pages + transit. They are the largest lever on G8
bytes per trip after the pages themselves, and the report does not yet attribute them per file. The A/B run with
`OPENNAV_FILE_CACHE=keep` reads 0.41x its logical bytes physically: repeated reads hit the page cache. That page
cache is what pushes the peak to 493 MB, so the reads cost either memory (G6) or disk (G8). Readahead was 128 KB
here. WSL2's default `read_ahead_kb=8192` charged about 100 MB more library cache than 128 KB did
(wsl-host.md). Reports carry `host.disk.read_ahead_kb` (data disk) and `python_prefix_read_ahead_kb` (the disk with
the libraries).

## What this does not do yet

* smaps is read once per run, at the steady reading, not sampled.
* The `scratch` line covers the persistent native search state (current, per thread). Temporaries inside one
  native call, numpy temporaries, Python objects and allocator overhead are not in it: the remaining 3-5 % gap on
  G6. On the multi-state package under the Windows Job Object, process commit grows about 60-70 MB more than the
  ledger over 1,200-2,400 trips (about 15 MB of it Python's small-object arenas); the old high-water `scratch`
  line hid about 30 MB of that (section 14 of multistate-results.md). Not attributed further.
* Python modules and shared libraries are ordinary cached file reads (~74 MB `file` on G6, charged once per group).
* With page-cache dropping, every repeated page read is a disk read. G6 read 688 MB of pages for 100 trips;
  `pgmajfault` does not count `pread`. The read volume per trip at national scale is G8's question; the Atlanta
  check (`io_within_disk_budget`) uses Atlanta's bytes per trip, which is not the national mix.
* Worker processes are spawned (Windows) or forked from a numpy-free coordinator (Linux default), so the
  interpreter is not shared between workers (runtime line about 54 MB anon per worker on Linux, 93 MB commit on
  Windows). `--worker-mode threads` shares it (and the bound graph and page cache) instead.
* Unaccounted anon grows with trips. On 2,000 Atlanta trips the steady difference was −0.18 and −0.13 with
  processes (two CI runs on different runners; −0.18 fails the 15 % rule), −0.36 with threads on glibc's default allocator and
  −0.08 to −0.09 with threads and `MALLOC_MMAP_THRESHOLD_=131072`. A 100,000-trip run may fail the rule in either
  mode; not measured.
* Disk speed is measured by the separate `diskread` benchmark, not by the measured run. The physical read rate of
  a run is in `physical_io`, but only when the `io` controller is delegated. A first cold-read check of the WSL2
  host (contended, so not a sustained rate) is in [wsl-host.md](wsl-host.md).
* A single 100-trip Atlanta run is not national evidence and says nothing about G7/G9.
