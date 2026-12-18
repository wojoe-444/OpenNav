# Tile parity tests and gates: what is covered, how to run it, what Atlanta measured

Work-plan steps 4, 6 and 7 of [national-tiles.md](national-tiles.md) (#56): the two-tile fixture
(section 10), the cross-tile parity tests P1-P8 (section 11) and gates G2-G5 (section 12), for `car@1`
and, since the correctness-gaps change (below), tile-level `hgv@1`. P7 on the monolithic union package is
in [access-profiles.md](access-profiles.md); P7 on tiles is below. G0, G1 and G6-G9 are out of scope.

Code: `opennav/tiles/native_pages.py` (shortcut validity key), `opennav/tiles/allowed.py` (unpacked-edge
check), `opennav/tiles/batch.py` (1..N worker processes), `benchmarks/tile_gates.py` (Atlanta runs).
Offline CI versions: `tests/test_tile_gates.py`. P8 uses the streaming builder's national@1 preset
(`opennav/tiles/stream.py`, [tile-usage.md](tile-usage.md)) unchanged.

## Shortcut validity (design 7.5)

The shortcuts the tile router uses are the prepared sidecar (`prepare_pages`: weighted pages, the reverse
bound graph and the exact affine transit cores of `transit.bin`). Its `index.json` now carries a full
validity key, checked field by field when it is opened, failing closed with `TileMismatchError` that names
every differing field (most fundamental first):

| Field | What it binds |
|---|---|
| `schema` | page/transit encoding (`native-car-pages-v1`) |
| `profile` | the package's profile (`car@1`) and the router's requested profile (`TileRouter(profile=...)`) |
| `data_version` | the package's data version |
| `tile_sha256` | SHA-256 of every source tile; each page, bound and transit core spans exactly one tile. A mismatch lists the stale tile ids |
| `package` | the package manifest hash (boundaries, totals, everything else) |
| `cost_model` | SHA-256 of `engine/profile.py` (turn model and traffic model code). Any edit there needs a rebuild |
| `time_key` | domain `every-minute+free` and the SHA-256 of the exact convex hull of all 2,881 traffic points the transit cores were built over. A change to the time model (for example `am_peak_hour`) is a time-key mismatch |
| `params_key` | SHA-256 of every `Params` field |

The index is hash-chained, so editing the key without re-hashing is an integrity error, and re-hashing a
forged key is still a mismatch. A sidecar from before this change has no key and is refused (`missing`):
rebuild it with `prepare_pages`. A tile edited on disk while the manifest still names the old hash is
caught at its next read or by `TileStore(verify="full")`; if the manifest is re-chained to the edited
bytes, the sidecar is refused (`tile_sha256 ... stale tiles [n]`). Transit cores are exact for every
minute, so a weekend-scale change leaves the hull, and therefore the time key, unchanged (weekend points
are a scaled copy inside it); the sidecar is still refused through `params_key`.

The Rust prototype overlay (`native/src/overlay.rs`, monolithic graph) already had its key
(`ValidityKey`: profile, profile hash, time key, params key, data version, schema, per-tile hash) with
negative tests in `native/tests/handbuilt.rs:138` and `native/src/parity.rs:274,319,377`; unchanged.

`PathChecker(store).violations(route.edges)` checks that each unpacked edge is a stored routable edge of
its tile (not a profile-denied x-edge) and each consecutive pair is a stored turn of the tile that owns
it. It reads only the package, not the sidecar that produced the route. The Atlanta benchmark also checks
every route against the monolithic car graph's edge and turn sets (`MonoChecker`).

Runtime check (G4, design 7.5): both tile routers (`TileRouter`, `NativeTileRouter`) pass every route
through a `PathGuard` (`opennav/tiles/allowed.py`) before returning it. Mode from `TileRouter(...,
path_check=)`, else the environment variable `OPENNAV_PATH_CHECK`, else `sample:1000`:

| Mode | Checks | On a violation |
|---|---|---|
| `all` (debug; the test suite sets it in `tests/conftest.py`) | every route | raises `PathViolationError` (a `TileIntegrityError`) |
| `sample:N` (production default N = 1000) | one route in N, uniformly: routes N, 2N, ... (the first route is not special, so a short run pays the production rate) | raises `PathViolationError` |
| `off` | none | - |

`router.path_guard.stats()` gives the production counter: mode, routes, checked, violations and the
seconds spent checking. The ledger line is `path_check` (its own tile cache, 16 MB by default). The check
reads only the package, never the sidecar that produced the route. Tests:
`tests/test_tile_gates.py:435` (counts, sampling, a forged route raises) and `:467` (native router).

## Gap table

"Before" is the base this work started from (`c212efd`), with what landed upstream meanwhile (through
`06bfa9e`: #108 access profiles and P7, #110 streaming builder, #109/#113 measurement) noted where it
changes a row. "Atlanta" means `benchmarks/tile_gates.py` on the local 1,010,903-edge graph, results below.
Line numbers refer to the files as of this change.

### Section 10: two-tile fixture

| # | Item | Before | After |
|---|---|---|---|
| 1 | Build: car multisets equal; car view has no HGV | covered: `tests/test_tiles.py:142`, `:412` | covered (unchanged) |
| 1 | Union view holds HGV once per direction as allowed for `hgv@1` | partial: x-edges stored once per direction (`tests/test_tiles.py:426`); `hgv@1` evaluator and monolithic union package since #108 | covered: an `hgv@1` tile package holds HGV as routable edges and BC/car-only pieces as x-edges, equal to `build_graph(profile=HGV1)` by P1 (`tests/test_tile_hgv.py:63`, `:85`) |
| 2 | Ownership: one owner per edge; ghosts exactly for cross-cut arcs | covered: `tests/test_tiles.py:142` | covered |
| 2 | Foreign geometry in the snap index of each tile it crosses | partial: snapping uses tile extents and the 64 nearest vertices, not per-tile listings; behaviour tested `tests/test_tiles.py:242` | partial (mechanism differs from the design; behaviour covered) |
| 3 | Snap: K bulge, on/within 1 m of the cut, beyond R_max | covered: `tests/test_tiles.py:242`, `:266` (ties skipped, not listed) | covered |
| 4 | Routes `car@1`, both directions, free flow and 08:00, same-edge and in-tile | covered: `tests/test_tiles.py:199`, `:221` | covered |
| 4 | Same routes for `hgv@1` | missing | covered: every fixture route, free flow and 08:00, against the hgv oracle (`tests/test_tile_hgv.py:107`, `:114`) |
| 5 | Car never uses HGV or BC backwards; TURN-1/2/3 | covered: `tests/test_tiles.py:169`, `:213` | covered; plus path-level negative controls `tests/test_tile_gates.py:206` |
| 5 | `hgv@1` uses HGV on A->H, never BC | missing | covered: `tests/test_tile_hgv.py:126` |
| 6 | Car overlay queried as hgv fails closed | missing (sidecar had no profile key) | covered: `tests/test_tile_gates.py:94`; both directions and a forged `profile_content_hash`, `tests/test_tile_hgv.py:144` |
| 6 | Overlay with a tampered tile hash rejected | partial: page/bounds/transit tamper `tests/test_native_tiles.py:131`, `:350`; sidecar bound only to the package hash | covered: `tests/test_tile_gates.py:110` |
| 6 | Every unpacked edge allowed for the profile | missing | covered: `tests/test_tile_gates.py:175`, `:206`, native `:229`; hgv `tests/test_tile_hgv.py:169`; at runtime (`PathGuard`, above); Atlanta below |
| 6 | hgv route through the overlay equals monolithic | missing | covered: `tests/test_tile_hgv.py:184`; Atlanta P7 below |
| 7 | Independence: 1-tile cache, unbounded, either order | covered: `tests/test_tiles.py:276`, `tests/test_native_tiles.py:288` | covered; plus workers, `tests/test_tile_gates.py:249` |

### Section 11: parity tests (Atlanta as 16, 64 and 256 tiles)

| ID | Before | After |
|---|---|---|
| P1 build | partial: `check_build_parity` on fixture/grid (`tests/test_tiles.py:142`, `:496`); one Atlanta 64-tile run (`docs/tile-usage.md:117`), no script, no 16/256 | Atlanta 16/64/256 measured (below) |
| P2 search | partial: 60 random seed-52 Atlanta trips on 64 tiles (`benchmarks/native_tiles_atlanta.py`, `native/tiles.md:274`), 80 grid pairs (`tests/test_tiles.py:496`); no strata, no near-cut set | 4 x 1,000 stratified + 1,000 near-cut pairs, 3 cuts (below); harness tested `tests/test_tile_gates.py:399` |
| P3 boundary turns | partial: fixture (`tests/test_tiles.py:169`, `:230`), random grid bans; crossing bans never counted on Atlanta | every crossing ban and ghost restricted entry, counted, 3 cuts (below) |
| P4 snap | partial: 800 Atlanta endpoints (`native/tiles.md:310`), grid (`tests/test_tile_snap.py:82`) | 18,000 random + 2,000 within 10 m of a cut, per cut (below) |
| P5 metrics | partial: f64 relative 1e-9 in the Atlanta benchmark | same, on every P2 pair with an identical path (below). Production f32/f16 columns do not exist: that half stays **open** |
| P6 order | partial: cache size and query order (`tests/test_tiles.py:276`, `tests/test_native_tiles.py:288`); no multi-worker runner | 1 vs 2 workers, cache 0 / 64 MB / 2 GB, tile / random / input order: `tests/test_tile_gates.py:249`, `:263`; Atlanta below |
| P7 profile | missing at `c212efd`; since #108/#111 measured on the monolithic union package, 1,000 car + 1,000 hgv pairs identical to their oracles ([access-profiles.md](access-profiles.md)) | on tiles: a car and an hgv package, each against its own oracle (below) |
| P8 traffic | missing at `c212efd`; #110 added national@1 (one anchor per metro) with stored columns tested on synthetic data (`tests/test_stream_build.py:218`), no ETAs, not on Atlanta | columns and ETAs: `tests/test_tile_gates.py:308`, `:318`, independent snaps `:354`; Atlanta below (pass, with R5) |

### Section 12: gates

| Gate | Before | After |
|---|---|---|
| G2 build parity | partial: P1 as above; shuffled rebuild byte-identical on the fixture only (`tests/test_tiles.py:399`); #110 measured the Atlanta shuffle (`docs/tile-usage.md:128`) | met with graph build 2 (below): both builders byte-identical under shuffle and to each other; tests `tests/test_stream_build.py:202`, `:217` |
| G3 correctness | partial: fixture car items green; P2/P3/P4 not at design scale | car and hgv fixture items as above; P2/P3/P4 measured (below) |
| G4 shortcut validity | partial: Rust prototype overlay negatives (`native/tests/handbuilt.rs:138`, `native/src/parity.rs:274`, `:319`); tile sidecar refused only params changes and byte tampering | all negative tests (`tests/test_tile_gates.py:94-172`); unpacked-edge check over 12,035 Atlanta routes per cut (below); runtime `PathGuard` in both routers |
| G5 determinism | partial (P6 partial) | measured (below) |

## Atlanta results

All numbers here were **measured** in a single run of each phase. Host: Windows 11 laptop with 8 logical
cores, shared with three other agents throughout, so wall times are contended and
indicative only. Input: the local Atlanta `graph.pkl` and `segments.parquet` (1,010,903 edges, 435,503
nodes, 1,838,541 turn arcs). Corpus seed 56; raw JSON is under `ROOT/gates/`. Packages t16, t64 and t256
are the in-memory builder's (`benchmarks.native_tiles_atlanta build`), each with the prepared sidecar
(fine bounds, snap blocks, exact transit cores). The native router used a 64 MB page cache. Code: this
branch. P8, the streaming half of G2 and the t256 routing ran after the rebase on `06bfa9e`. The corpus,
the oracle, P1, P6, the in-memory half of G2 and the t16/t64 routing ran on the same changes before the
rebase. The rebase added only ledger hooks and bounded readers to the code those phases use, and
`engine/profile.py`, which the sidecar key hashes, is identical.
No result was dropped from a denominator. Every exclusion and tie is counted below.

The correctness-gaps change (graph build 2, R5, tile-level hgv@1, runtime path check) re-ran P7 on tiles,
P8 (router only) and G2 with P1 at 64 tiles on graph build 2, plus the multi-state snap check, on the same
host (shared with one other agent). P1-P6 at 16/64/256 tiles below are the earlier graph build 1 runs.

### Summary

| Test / gate | Result | Exact counts |
|---|---|---|
| P1 build | **pass**, 3 cuts | 0 missing, extra, duplicate or unresolved edges, nodes, arcs or ghosts; every field difference 0 |
| P2 search | **pass**, 3 cuts (ties listed) | 5,000 pairs per cut: 4,999 identical + 1 exact-tie equal-cost alternative; 0 snap differences, 0 missing |
| P3 boundary turns | **pass**, 3 cuts (ties listed) | t16 425 cases: 419 + 2 ties + 4 same failure; t64 901: 892 + 4 + 5; t256 1,898: 1,888 + 5 + 5 |
| P4 snap | **pass**, 3 cuts | 18,000 random: 17,991 identical + 9 no road in both; 2,000 within 10 m of each cut: 2,000 identical; 0 ties, 0 differences |
| P5 metrics (f64) | **pass** | 4,999 identical-path pairs per cut: max relative ETA error 2.4e-16, distance 0, 0 over 1e-9. f32/f16 columns do not exist (open) |
| P6 / G5 determinism | **pass** | 10,000 trips x 6 configurations, one SHA-256 digest, 0 differing trips |
| P7 profile (tiles) | **pass** (P2 rules; ties listed) | car@1: 981 identical paths + 1 exact-tie equal-cost alternative + 18 same failure; hgv@1: 936 identical paths + 64 same failure; 0 snap differences; 0 route violations (runtime guard, every route) |
| P8 traffic | **pass** (with R5, per-area projection latitude) | 1,010,903 Atlanta edges, 0 column differences; independent snaps 5,000/5,000 identical (0 snap, path or ETA differences; 108/5,000 before R5); 5,000/5,000 with snaps moved by key |
| G2 build parity | **pass** (graph build 2) | in-memory: shuffle 64/64 tiles identical, manifest hash equal; streaming: 64/64, equal; in-memory vs streaming: 64/64 byte-identical; P1 streaming vs the canonical oracle: 0 differences |
| G3 correctness | **pass** for P2/P3/P4 (car) as above; hgv fixture items covered | |
| G4 shortcut validity | **pass** | negative tests in CI; 12,035 routes per cut, 0 unpacked edges disallowed (package check), 0 outside the monolithic car graph; runtime `PathGuard` in both routers |

### P1 build parity (`p1-tN.json`)

| Cut | Edges | Nodes | Arcs | Cross-tile arcs | Missing / extra / dup / unresolved | Field diffs | Check s |
|---|---:|---:|---:|---:|---|---|---:|
| 16 | 1,010,903 | 435,503 | 1,838,541 | 13,152 | 0 / 0 / 0 / 0 | all 0 | 73.6 |
| 64 | 1,010,903 | 435,503 | 1,838,541 | 27,973 | 0 / 0 / 0 / 0 | all 0 | 62.3 |
| 256 | 1,010,903 | 435,503 | 1,838,541 | 57,593 | 0 / 0 / 0 / 0 | all 0 | 69.2 |

### P2 search, P5 metrics

The corpus has 4 strata of 1,000 pairs each, by number of cut crossings on the 64-tile oracle path (0, 1,
2, 3 or more). It also has 1,000 pairs whose origin is within 50 m of a 64-tile cut (swapped with the
destination half the time). Origins are random graph nodes jittered by up to 0.0002 degrees, inside the
Atlanta region box. The trip length is log-uniform between 150 m and 40 km, and narrows to 0.8-9 km once
stratum 0 or 3+ is full; the destination is at that distance in a random direction. Pairs alternate free
flow and traffic. A traffic departure falls at a random minute between 05:00 and 22:00, on a Wednesday
(80 %) or a Saturday (20 %). Generation drew 7,820 candidates and rejected
2,820: 109 with no road within the snap radius at an endpoint, 127 unreachable in the oracle, and 2,584
whose stratum was already full. Rejections happen before the test and are listed here, not hidden. The
near-cut set took 26,541 point draws. A pair matches when the snaps are the same and the edge path, cost,
ETA and distance are equal (cost within 1e-3 s, ETA and distance within 1e-9 relative). A different path
of equal cost is reported as an equal-cost alternative.

| Cut | Set | n | Match | Equal-cost alt. | Snap differs | Missing | Crossings on this cut (0 / 1 / 2 / 3+) |
|---|---|---:|---:|---:|---:|---:|---|
| 16 | strata 0, 1, 2 | 3,000 | 3,000 | 0 | 0 | 0 | by stratum: 967/17/9/7, 573/393/17/17, 369/356/235/40 |
| 16 | stratum 3+ | 1,000 | 999 | 1 | 0 | 0 | 89/171/230/510 |
| 16 | near cut | 1,000 | 1,000 | 0 | 0 | 0 | 445/235/136/184 |
| 64 | strata 0, 1, 2 | 3,000 | 3,000 | 0 | 0 | 0 | as stratified |
| 64 | stratum 3+ | 1,000 | 999 | 1 | 0 | 0 | 0/0/0/1,000 |
| 64 | near cut | 1,000 | 1,000 | 0 | 0 | 0 | 154/292/166/388 |
| 256 | strata 0, 1, 2 | 3,000 | 3,000 | 0 | 0 | 0 | by stratum: 642/186/113/59, 34/319/260/387, 17/53/230/700 |
| 256 | stratum 3+ | 1,000 | 999 | 1 | 0 | 0 | 2/8/13/977 |
| 256 | near cut | 1,000 | 1,000 | 0 | 0 | 0 | 133/241/142/484 |

The single tie (`p2:3314`, 81 edges each way) is a different path with the same cost and ETA to the bit;
distances differ by 3.6e-12 m. It is listed rather than counted as a match.

P5 (f64 columns): on the 4,999 identical-path pairs per cut, the worst relative ETA difference was
1.3e-16 at t16 and 2.4e-16 at t64 and t256. The worst distance difference was 0, and 0 pairs exceeded 1e-9.

### P3 boundary turns

The cases are every turn ban that crosses the cut and every ghost restricted entry of each cut. Each case
is routed between the midpoints of its from-edge and to-edge; the comparison rules are as in P2.

| Cut | Crossing bans | Ghost restricted entries | Cases | Match | Equal-cost alt. | Same failure (unreachable in both) |
|---|---:|---:|---:|---:|---:|---:|
| 16 | 21 | 404 | 425 | 419 | 2 | 4 |
| 64 | 48 | 853 | 901 | 892 | 4 | 5 |
| 256 | 114 | 1,784 | 1,898 | 1,888 | 5 | 5 |

Every equal-cost alternative in P2 and P3 is an exact tie: |Δcost| ≤ 5.7e-14 s, |ΔETA| ≤ 1.5e-14 s and
|Δdistance| ≤ 3.7e-12 m. P3 mismatches: 0.

### P4 snap

These are the same points on every cut. The tile snap must equal the oracle's (edges, fractions within
1e-6, distance). A difference where the tile snap flags a tie would be listed separately; there were none.

| Cut | Set | n | Identical | No road in both | Tie-flagged diff | Differs | Outcome differs |
|---|---|---:|---:|---:|---:|---:|---:|
| 16, 64, 256 (each) | random (graph nodes jittered by up to 0.0002 deg) | 18,000 | 17,991 | 9 | 0 | 0 | 0 |
| 16, 64, 256 (each) | within 10 m of that cut | 2,000 | 2,000 | 0 | 0 | 0 | 0 |

### G4 shortcut validity (unpacked edges)

Every route the native sidecar router returned was checked, on each cut. The routes are 5,000 P2 pairs,
5,000 extra random pairs and 2,094 P3 cases, 12,094 items in all. 12,035 routed. The other 59 are 2 with
no road and 51 unreachable among the random pairs, plus 6 P3 cases unreachable in both. Each route was
checked by `PathChecker`, against the package: every edge is a stored routable edge of its tile, and every
consecutive pair is a stored turn arc. It was also checked against the monolithic car graph's edge and
turn sets.

| Cut | Routes checked | Disallowed (package) | Disallowed (monolith) | Route wall s | CPU s | Peak RSS |
|---|---:|---:|---:|---:|---:|---:|
| 16 | 12,035 | 0 | 0 | 4,186 | 3,157 | 626 MiB |
| 64 | 12,035 | 0 | 0 | 881 | 408 | 626 MiB |
| 256 | 12,035 | 0 | 0 | 813 | 706 | 625 MiB |

The 16-tile cut is slow because each tile's pages and transit core are about 20 MB, so a 64 MB page cache
churns. That is a speed observation, not a gate. How many of these routes used at least one transit-core
shortcut was not counted. The negative tests (wrong profile, tampered tile, stale params/time/cost model,
dropped or forged key) are the CI tests listed in the gap table.

### P6 / G5 determinism (`p6.json`, 64 tiles)

The trips are the 10,000 P2 and random pairs: 9,947 routed, 2 no road, 51 unreachable, the same in every
run. The digest is SHA-256 over status, edge keys and the bits of cost, distance, duration and the two
end fractions.

| Configuration | Wall s | Digest |
|---|---:|---|
| 1 worker, 64 MB, tile order | 517.2 | `e9263972…7550` |
| 2 workers, 64 MB, tile order | 263.6 | same |
| 1 worker, 0 B cache | 3,441.1 | same |
| 1 worker, 2 GB cache (unbounded) | 236.4 | same |
| 1 worker, 64 MB, random order | 237.1 | same |
| 2 workers, 64 MB, input order, chunk 97 | 122.3 | same |

Bitwise equal: **yes** (0 differing trips in every configuration). The wall times are contended and not a
speed claim.

### P8 traffic (`p8.json`, national@1)

All packages were built with the streaming builder at the 64-tile size.

| Package | Input | Mode | Edges | Atlanta lat0 / package `proj_lat0` |
|---|---|---|---:|---|
| alone | Atlanta parquet | national@1, anchor `atlanta` | 1,010,903 | 33.818113 / 33.818113 |
| both | Atlanta + synthetic metro (4,900 rows: 50 x 50 grid, 100 m, primary/secondary, at 33.75 N, 82.30 W) | national@1, anchors `atlanta`, `synthetic` | 1,020,703 | 33.818113 / 33.8168634 |
| both-global | the same two files | `--order canonical`, one global traffic model | 1,020,703 | - / 33.8168634 |

Stored traffic columns of the 1,010,903 Atlanta edges, by key, bit for bit against `alone`:

* `both`: 0 missing; 0 differences in `urban`, `inbound` and `dist_core_km`. The 9,800 synthetic edges
  all have their own non-zero `urban`.
* `both-global` (contrast, R4): `urban` differs on 999,225 edges, `inbound` and `dist_core_km` on all
  1,010,903.

ETAs on the 5,000 P2 pairs (all routed in `alone`):

| Against `alone` | Snaps | Compared | Identical (path, ETA, distance) | Path differs | ETA differs | Max relative ETA diff |
|---|---|---:|---:|---:|---:|---:|
| both | `alone`'s snaps, moved by edge key | 5,000 | **5,000** | 0 | 0 | 0 |
| both | snapped independently (R5) | 5,000 | **5,000** | 0 | 0 (0 snaps differ) | 0 |
| both-global | `alone`'s snaps, moved by edge key (first 1,000) | 1,000 | 504 | 0 | 496 | 6.4e-2 |
| both-global | snapped independently (first 1,000) | 1,000 | 14 | 0 | 986 | 6.4e-2 |

The row "both, snapped independently" is with R5 (below). Before it, the same row was 108/5,000
identical: 4,896 snaps differed, 0 paths, max relative ETA difference 1.95e-5. A second metro moved the
package's global `proj_lat0` (33.818113 to 33.8168634), the router snapped with it, and the snap fractions
shifted.

**R5, per-area projection latitude** (`TileStore.proj_lat0_at`, used by `TileRouter.snap_k` in both the
Python and the native router). A national@1 package snaps a point inside an anchor's box (inclusive; the
lowest domain number wins where boxes overlap) with that anchor's `lat0`, else with its home tile's
`proj_lat0`, else with the package's. Other packages keep the package `proj_lat0` (`proj_rule`
`package`), so single-metro packages snap exactly as before and as the oracle does. The anchor's `lat0`
is the median latitude of its nodes, which for a metro package equals the oracle's `Router._k` latitude.
Measured after R5 on the same packages (`p8.json`, packages built by the streaming builder of #115;
R5 is a router-only change): **5,000/5,000 identical** with independent snaps, 0 snap, path, ETA or status
differences, max relative ETA difference 0. Contrast `both-global` (no anchors, package `proj_lat0`), first
1,000: 14 identical with independent snaps, 504 with snaps moved by key, max relative ETA difference
6.37e-2. Tests: `tests/test_tile_gates.py:354` (independent snaps and ETAs), `:385` (rules).

### G2 with graph build 2 (`g2c.json`, seed 56, 64 tiles)

`engine/graph.build_graph` now gives a node the coordinates of its smallest `(segment id, piece, end)`
piece end, the streaming builder's canonical rule (`GRAPH_BUILD = 2`, `meta["graph_build"]`), and
`CostModel.urban` sums major-road lengths in edge-key order with a plain sequential loop (Python 3.12's
`sum` compensates and would differ in the last bit from the streaming builder). Node numbering is still
first appearance, so the graph arrays keep their order. The streaming builder's default is now
`--order canonical`; `--order file` stays as the legacy graph-build-1 mode.

Coordinate shift on Atlanta, graph build 2 against the cached graph-build-1 `graph.pkl` (same node
numbering, every edge's endpoints equal; measured):

| Nodes | Moved | Median | p90 | p99 | Max | Over 0.1 m | Over 1 m |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 435,503 | 87,126 | 1.80 cm | 13.4 cm | 41.3 cm | 2.98 m | 12,783 | 64 |

Bitwise, 86,466 latitudes and 86,684 longitudes changed. Edge geometry, lengths and bearings are identical
(they come from the segment geometry, not the node), and the median latitude (the router's `_k`) is
33.818113 before and after. In the monolithic engine node positions enter only that median and the native
engine's landmark seed choice (search speed, not results). In tiles they enter the Morton partition (tile
cuts move) and the keys of nodes without a car edge, which hash coordinates.

Version keys bumped: `GRAPH_BUILD` (region recipe `graph_build`, so region packages rebuild), union `FORMAT_VERSION` 3 (v2 union packages fail closed), and every `graph.pkl` cache
is rebuilt because `engine/graph.py` changed (`code_mtime`). The golden graph digests were re-frozen: on
the offline golden corpus only `meta` changed; the opt-in Atlanta graph digest is now `62ea326a...` (was
`10c9107f...`), with the access and ban digests unchanged.

| Comparison | Tiles identical | Manifest hash |
|---|---:|---|
| in-memory `build_tiles_from_parquet`: original vs shuffled parquet | **64 / 64** | equal |
| streaming (canonical): original vs shuffled | **64 / 64** | equal |
| in-memory vs streaming, original | **64 / 64** | equal |

P1, streaming package against the graph-build-2 oracle: 1,010,903 edges, 435,503 nodes, 1,838,541 arcs
(27,973 cross-tile); 0 missing, extra, duplicate or unknown edges, nodes or arcs, 0 unresolved ghosts,
every field difference 0. Builds (contended): graph 184 s; in-memory 489 s and 505 s; streaming 97 s and
109 s. **G2 met.** Offline: `tests/test_stream_build.py:202` (oracle byte-identical under two shuffles
and equal to the stream), `:217` (the node rule), `:229` (legacy `--order file` differs only in row-order
choices).

### G2 before graph build 2 (`g2.json`, seed 56, 64 tiles; superseded)

| Builder | Original vs shuffled | Manifest hash | P1 against the oracle |
|---|---|---|---|
| in-memory `build_tiles_from_parquet` (oracle row-order semantics) | **0 / 64** tiles identical | differs | passes (above) |
| streaming `--order canonical` | **64 / 64** tiles identical | equal | does not pass: 86,519 node coordinates, 168 node keys and the Morton cuts differ from the oracle (measured by #110, `docs/tile-usage.md:136`) |

Why the oracle-order build moves: `engine/graph.build_graph` takes a node's coordinates from the first
segment end that touches the connector, in file order. 87,304 of 435,350 common nodes moved (median
1.8 cm, max 2.6 m), which moves the Morton cuts. `CostModel.urban` sums in edge order, so 993,452 edges
differ by at most 1e-15. 153 node keys differ, all on nodes without a car edge, whose key hashes their
coordinates. Builds: in-memory 434.7 s and 342.8 s (these used the pre-#108 builder: 2,254 x-edges
against 2,556 now; the car graph is the same); streaming 81.5 s and 79.7 s with 2 workers. G2 needs one
builder that both reproduces the oracle and is order-independent: graph build 2 above. (The 87,304 /
2.6 m figures here compared 435,350 common nodes across the two builders; the like-for-like graph
comparison above is 87,126 / 2.98 m.)

### P7 on tiles (`p7t-*.json`, `p7t-report.json`; graph build 2, 64-tile size)

One package per profile, each built by the streaming builder (`--profile car@1` / `--profile hgv@1`, canonical
order) from the local Atlanta parquet, with its prepared sidecar (fine bounds, snap blocks, exact transit
cores) and snap-order sidecar. The oracle of each profile is `build_graph(parquet, profile=...)` (graph
build 2) routed by the monolithic `Router`. The tile side is `NativeTileRouter(..., profile=...,
path_check="all")`, so every route also went through the runtime `PathGuard`, and every route was checked
against that profile's monolithic edge and turn sets. Pairs: 1,000, built with the monolithic P7 rule
([access-profiles.md](access-profiles.md)): seed 56007, random car-graph nodes jittered by up to 0.0004
degrees, even pairs free flow, odd pairs Tue 2026-11-17 08:00 -05:00. They are regenerated from the graph
build 2 node coordinates, so they are not the monolithic run's exact points. The same 1,000 pairs were used
for both profiles. Comparison: the P2 rules (`classify`).

| | car@1 | hgv@1 |
|---|---:|---:|
| P1, package vs its oracle | 0 differences (1,010,903 edges, 1,838,541 arcs, 64 tiles) | 0 differences (1,006,356 edges, 1,827,502 arcs, 63 tiles; 7,103 x-edges, 4,101 bans) |
| Pairs | 1,000 | 1,000 |
| Oracle routed / unreachable / no road | 982 / 18 / 0 | 936 / 64 / 0 |
| Identical path, metrics within P2 tolerances | **981** | **936** |
| Equal-cost alternative (listed) | 1 (pair 782: distance and ETA bitwise equal, cost 1.3e-12 s apart) | 0 |
| Same failure (unreachable in both) | 18 | 64 |
| Snap differences / tie-flagged snaps | 0 / 0 | 0 / 0 |
| Path, metric or outcome mismatches | 0 | 0 |
| Cost bitwise equal (of identical paths) | 168 | 136 |
| ETA bitwise equal (of identical paths) | 971 | 927 |
| Max cost difference, max relative ETA difference, distance | 4.5e-12 s, 2.5e-16, 0 | 5.5e-12 s, 3.0e-16, 0 |
| Runtime guard: routes checked / violations | 982 / 0 | 936 / 0 |
| Routes outside the profile's monolithic edge or turn sets | 0 | 0 |

So P7 on tiles passes under the P2 rules, not bitwise: the tile router sums costs in a different order,
so costs differ in the last bits (at most 5.5e-12 s). The monolithic P7 run on the union package was
bitwise equal. The profiles really differ here: of the 936 pairs both route, 551 take a different path
(median hgv/car ETA ratio 1.101 on those). 46 pairs route for car only and 0 for hgv only. Package builds:
car 83 s, hgv not timed (contended). Sidecar preparation: car 129 s. The guard in `all` mode
cost 187 s for 982 car routes (about 0.19 s a route, each tile re-read through its 16 MB cache), which is
why production samples every 1,000th route. Wall times were contended and are not a speed claim.

### R5 on the multi-state package (`r5ms.json`, snapping only)

The package of [multistate-results.md](multistate-results.md) (national@1, 1,667 tiles, anchors Atlanta,
Birmingham, Charleston, Charlotte, Nashville, Raleigh; global `proj_lat0` 34.746558; built before this
change and used read-only), opened with this branch's Python `TileRouter` (`proj_rule` `anchor-or-tile`).
The oracle for each metro is `build_graph` (graph build 2) of that metro's clip (the multi-state rows
whose bbox meets the anchor box, as `ms-pkg`'s anchor input), snapped with the monolithic `Router.snap`. The
anchor `lat0` and the clip graph's median latitude are equal: 33.818113 (Atlanta) and 35.2096387291
(Charlotte). Points: the 600 endpoints of the earlier 300 parity trips per metro, plus 2,000 random clip
nodes jittered by up to 0.0002 degrees inside the anchor box (seed 56). The package has no snap-order
sidecar (that needs the monolithic graph at build time), so the tile snap breaks exact distance ties by
stable edge key and flags them, while the oracle breaks them by edge index.

| Metro | Points | Identical | No road in both | Differ | of which tie-flagged | Untied differences | Fraction-only differences |
|---|---:|---:|---:|---:|---:|---:|---:|
| Atlanta | 2,600 | **2,549** | 3 | 48 | 48 | **0** | 0 |
| Charlotte | 2,600 | **2,546** | 0 | 54 | 54 | **0** | 0 |

Every difference is a flagged tie resolved to another edge; 31 (Atlanta) and 36 (Charlotte) flagged ties
resolved the same way as the oracle. No snap changed only its fraction (largest fraction difference 0), so
the projection constant matches the oracle's exactly. Routing on this package was not re-run here.

### Still open

* P5 for production f32/f16 columns: they do not exist; only the f64 half is measured.
* P1-P6 above were measured with graph build 1 packages. They were re-run on graph build 2 at all three
  cuts ([multistate-results.md](multistate-results.md) section 19). The counts are the same, apart from P3 items
  that moved with the shifted nodes; every path difference is an exact tie. **Closed.**
* Multi-state snaps: the 48 + 54 tie-flagged differences above are tie-break order, not projection. A package
  built with `build-streaming --snap-order` resolves them exactly: 0 differences in 41,184 points over two
  metros, and the snap order equals each clip oracle's edge order with 0 rank inversions
  ([multistate-results.md](multistate-results.md) section 19). **Closed** for packages built with
  `--snap-order`.
* Atlanta only for P1-P3 and P5-P6; the multi-state package is checked for snapping (P4) and G4 only.

## Reproduce

```powershell
$env:PATH = "$HOME\.cargo\bin;$env:PATH"
cargo build --offline --release --lib --manifest-path native/Cargo.toml
$G = 'native/target/tile-gates'
foreach ($n in @(@(16, 63500), @(64, 16000), @(256, 3960))) {
    python -m benchmarks.native_tiles_atlanta build "$G/t$($n[0])" --tile-edges $n[1] --rows 4
    python -m benchmarks.native_tiles_atlanta prepare "$G/t$($n[0])" --pages "$G/t$($n[0])-pages" --fine-bounds --snap-index --transit-core
}
python -m benchmarks.tile_gates corpus $G
python -m benchmarks.tile_gates oracle $G --shard 0/2   # and 1/2, in parallel; resumable
foreach ($n in 16, 64, 256) { python -m benchmarks.tile_gates native $G --tiles $n; python -m benchmarks.tile_gates p1 $G --tiles $n }
python -m benchmarks.tile_gates matched $G
python -m benchmarks.tile_gates p6 $G
python -m benchmarks.tile_gates p8 $G
python -m benchmarks.tile_gates g2 $G                 # superseded by g2c (graph build 2)
python -m benchmarks.tile_gates report $G             # gates/report.json
$env:OPENNAV_TILE_LIBRARY = "$PWD/native/target/release/opennav_shortcuts.dll"
python -m benchmarks.tile_gates g2c $G                # graph build 2: shift, shuffles, P1
python -m benchmarks.tile_gates p7t $G --profile car@1
python -m benchmarks.tile_gates p7t $G --profile hgv@1
python -m benchmarks.tile_gates p7report $G           # gates/p7t-report.json
python -m benchmarks.tile_gates r5ms $G --ms-data ~/opennav-data --pairs 2000
```

Fast offline versions: `python -m pytest -q tests/test_tile_gates.py` (the native variants skip unless the
tiled library is built, as in `native/tiles.md`).
