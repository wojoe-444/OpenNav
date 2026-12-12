# Opt-in native batch summaries on a prebuilt metro

Run from the repository root with the ordinary engine dependencies, a trusted local Atlanta
`graph.pkl`, and a Rust toolchain. The benchmark also needs `psutil`. Nothing fetches or builds a
region, saves a second graph or changes the default CLI. Build the library before running the Python
tests (the library cases skip if absent). Limit BLAS threads **before Python starts**: an unrestricted
Windows smoke run reserved over 1.2 GB peak process commit even though peak working set was 737 MB.

```powershell
$env:PATH = "$HOME\.cargo\bin;$env:PATH"
$env:OPENBLAS_NUM_THREADS = '1'; $env:OMP_NUM_THREADS = '1'; $env:MKL_NUM_THREADS = '1'
cargo build --offline --release --manifest-path native/Cargo.toml
cargo test --offline --manifest-path native/Cargo.toml
python -m pytest -q tests/test_native_summary.py tests/test_summary.py
python -m opennav.engine.native input.csv output.csv
```

Same input/output columns, ordered errors, `-` for standard streams and exclusive output creation
as `opennav.batch.run_batch_files`. One region (`--region atlanta`), one process, one sequential
stream. `--no-landmarks` runs bounded Dijkstra; `--eager-traffic` uses the normal weight cache.
This source-checkout experiment needs a matching release library. Missing library or graph is a
startup error; use the ordinary Python CLI instead. Rebuild after changing the Rust ABI.

## What changed

* `opennav/engine/native.py` uses `Router._build_turns` unchanged. The compact snap builder allocates
  the final point array once, copies densely sampled runs, densifies sparse edges in engine order,
  uses int32 owners and keeps only projected coordinates. `Router.snap` itself is unchanged.
  At an endpoint, summing the prefix plus the last segment can round slightly higher than summing
  the whole polyline. The bridge allows up to eight binary64 steps above 1, but still rejects
  negative, nonfinite or larger fractions, empty snaps and out-of-range edge IDs. It keeps the
  original fractions: rounding both to 1 could turn a required loop into a direct same-edge trip.
* The bridge exports CSR offsets and targets once in memory. `native/src/bounded.rs` reuses a
  generation-stamped label array (16 bytes/edge) and heap. A trip starts on virtual copies; only
  an ahead target on the same copy can finish directly. All entered real edges, including a return
  to the starting edge, use the original allowed turns. Weights are clamped as in `Router.search`.
  The winning forward path, not the landmark distance, determines fractions and ETA. Real turn
  seconds exclude the access penalties used in search.
* Eight landmarks near the perimeter of the largest strongly connected component give 16 directed
  potentials per edge (32 bytes). SciPy runs forward and reverse Dijkstra **once** per landmark on
  free-flow routing weights. The triangle inequality bounds remaining cost by the maximum of
  `d(L,t)-d(L,v)` and `d(v,L)-d(t,L)` across landmarks. Complementing reverse distances makes both
  subtractions identical. Saturating at 65535 eighth-seconds (including unreachable) cannot increase
  positive gaps. Allow 0.25 s slack for flooring (<0.125 s) and floating point accumulation; the
  kernel limits graphs and totals to ten million edges and seconds, respectively. Add each goal's
  actual suffix cost before taking the minimum. Reopen improved labels; stop only when the remaining
  lower bound exceeds the best answer. No reverse addition order or path-time quantization.
* `--eager-traffic` rechecks edge times against free flow per changed weight array; cheaper metrics
  or replacement turn arrays disable bounds. The default evaluates the stock model on visited edges
  only, with per-trip `CostModel.peak` in the supplied wall clock, static free time, class ? urban,
  inbound and NumPy exponential falloff. It retains the model's multiplication order and clipping.
  Nonnegative peaks, nonnegative density and bounded direction, inbound and falloff guarantee
  factors ?1. Unsupported parameters, changed model arrays or mismatching feature probe use eager
  weights. This is not a generic plugin ABI: use eager mode for custom models. Use a fresh
  `NativeSearch` per immutable router/profile; don't mutate arrays in place or share across threads.
* Equal optimal predecessor or endpoint choices are handed to `Router.search` for its own tie
  order. The same exact fallback handles a path exceeding 4096 edges or numeric limits. It can
  allocate a full SciPy graph. Disconnected trips can exhaust the reachable component. Neither
  fallback nor worst-case memory is guaranteed to fit a hard cap.

## Offline benchmark

```powershell
python -m benchmarks.native_atlanta --method oracle --rows 256 --minutes 256
python -m benchmarks.native_atlanta --eager-traffic --rows 256 --minutes 256
python -m benchmarks.native_atlanta --rows 256 --minutes 256 --verify 64
python -m benchmarks.native_atlanta --rows 2048 --minutes 1440 --verify 8
python -m benchmarks.native_atlanta --method dijkstra --eager-traffic --rows 64
python -m benchmarks.native_atlanta --eager-traffic --rows 64
```

Windows dev host, affinity CPUs 0 and 1 (not isolated), 1,010,903 edges and 1,838,541 arcs. Seed 52,
distinct jittered road-node origins and independently drawn destinations throughout Atlanta; no
origin grouping, route caching or connectivity prefilter. Departures start Wednesday 08:15 UTC?05
and increment a minute modulo `--minutes`. The benchmark times `run_batch` on in-memory CSV including
parsing, region checks, both snaps, traffic, search, summary, errors and output formatting. `load_s`
includes pickle, model, turns and snap index. `export_s` includes CSR, scratch, preprocessing and
traffic features. Cold rate adds imports, load and export, not interpreter launch, corpus generation,
post-run `--verify` or disk I/O. Only successes count; time includes failures. Oracle runs use the
same compact index to isolate search. A separate stock `Engine(RoadGraph.load(...))` run produced
identical CSV for the 64 fixed-time rows.

| 256 different minutes, 251 valid, 5 failed | CSV seconds | CPU seconds | Valid/h excluding startup | Peak working set, bytes |
|---|---:|---:|---:|---:|
| Python `route_summary` | 120.60 | 103.70 | 7,492 | 677,752,832 |
| Native ALT, eager | 16.96 | 16.19 | 53,280 | 734,375,936 |
| Native ALT, lazy | 4.76 | 4.67 | 190,018 | 723,181,568 |

All three output SHA-256: `f6fa6c3dd08c038b1ec3ceb259e5e84ac4013fd72c923600d1cc413f175147e9`.
First 64 lazy results also matched the oracle **before** rounding, including errors. Lazy run:
1.30 s imports, 5.35 s load, 4.32 s export, 0.60 s snaps, 0.045 s weight setup, 4.01 s kernel
(including on-demand traffic), no fallback. Eager weight setup alone took 12.55 s. On the 64 fixed-time
rows, bounded Dijkstra expanded 30,971,719 states vs ALT's 4,774,194 (7.97 vs 0.94 kernel seconds).
The table predates an additional startup feature parity probe and snap validation. A
loaded-host 256-row rerun after these checks matched the digest, took 7.40 s for CSV (122,149 valid/h),
30.68 s startup and peaked at 734,040,064 working-set bytes. Do not interpret ratios as controlled
speedups on a shared machine.

After the endpoint fix, the 2,048-row release run routed **2,024** with 24 expected failures
(no route or no drivable road), one exact fallback and no invalid snaps. Output SHA-256:
`037deeec592ad2497366c3af202cbbba09175d20f88a3605a1700681a4b4cf7b`.
Imports, load and export took 1.57, 5.93 and 5.08 s. CSV took 43.35 s (37.88 CPU seconds):
5.28 s snaps, 0.40 s weight setup, 36.47 s kernel, 0.34 s fallback. Row p50/p95/p99 were
13.8/55.9/112.9 ms. **168,076 valid/h** excluding startup, **130,264** including it;
peak working set 761,143,296 bytes, peak process commit 775,876,608 bytes.

`--verify 8` matched Python exactly for the first eight rows only. A separate scan of all 4,096
endpoints found just one fraction above 1: origin edge 493046 on CSV ID 611, at `1.0000000000000002`.
Strict validation had rejected the entire snap, including reverse edge 493047 at 0. A separate
check of ID 611 matched Python's 191-edge path starting on 493047 and the unrounded summary
(`30186.403991398955` m, `1914.2974455706767` s), without fallback. This was not an exhaustive
oracle comparison of the corpus.

These are short-run Atlanta rates, not 100,000 completed routes. No Linux cgroup, swap-off, charged
file cache, two-vCPU quota or Lower-48 certification. This kernel keeps the metro resident; it does
not page #57 tiles, use the #58 prototype overlay, or solve national topology and memory scaling.
