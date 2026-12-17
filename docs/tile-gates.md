# Tile parity tests and gates: what is covered, how to run it, what Atlanta measured

Work-plan steps 4, 6 and 7 of [national-tiles.md](national-tiles.md) (#56): the two-tile fixture
(section 10), the cross-tile parity tests P1-P8 (section 11) and gates G2-G5 (section 12). Car only:
P7 (car vs hgv) and every `hgv@1` item belong to the access/profile work and are listed here as open,
not as passes. G0, G1 and G6-G9 are out of scope.

Code: `opennav/tiles/native_pages.py` (shortcut validity key), `opennav/tiles/allowed.py` (unpacked-edge
check), `opennav/tiles/batch.py` (1..N worker processes), `opennav/tiles/metro.py` (per-metro traffic
columns), `benchmarks/tile_gates.py` (Atlanta runs). Offline CI versions: `tests/test_tile_gates.py`.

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
every route against the monolithic car graph's edge and turn sets (`MonoChecker`). Neither is wired into
the router as a runtime assertion (design 7.5 asks for one; still open).

## Gap table

Status before this change (base `c212efd`) and after. "Atlanta" means `benchmarks/tile_gates.py` on the
local 1,010,903-edge graph, results below. Line numbers refer to the files as of this change.

### Section 10: two-tile fixture

| # | Item | Before | After |
|---|---|---|---|
| 1 | Build: car multisets equal; car view has no HGV | covered: `tests/test_tiles.py:142`, `:412` | covered (unchanged) |
| 1 | Union view holds HGV once per direction as allowed for `hgv@1` | partial: x-edges stored once per direction (`tests/test_tiles.py:426`), `heavy_access` prototype, no `hgv@1` evaluator | partial, **open: hgv@1 (other agent)** |
| 2 | Ownership: one owner per edge; ghosts exactly for cross-cut arcs | covered: `tests/test_tiles.py:142` | covered |
| 2 | Foreign geometry in the snap index of each tile it crosses | partial: snapping uses tile extents and the 64 nearest vertices, not per-tile listings; behaviour tested `tests/test_tiles.py:242` | partial (mechanism differs from the design; behaviour covered) |
| 3 | Snap: K bulge, on/within 1 m of the cut, beyond R_max | covered: `tests/test_tiles.py:242`, `:266` (ties skipped, not listed) | covered |
| 4 | Routes `car@1`, both directions, free flow and 08:00, same-edge and in-tile | covered: `tests/test_tiles.py:199`, `:221` | covered |
| 4 | Same routes for `hgv@1` | missing | **open: hgv@1 (other agent)** |
| 5 | Car never uses HGV or BC backwards; TURN-1/2/3 | covered: `tests/test_tiles.py:169`, `:213` | covered; plus path-level negative controls `tests/test_tile_gates.py:207` |
| 5 | `hgv@1` uses HGV on A->H, never BC | missing | **open: hgv@1 (other agent)** |
| 6 | Car overlay queried as hgv fails closed | missing (sidecar had no profile key) | covered: `tests/test_tile_gates.py:95` |
| 6 | Overlay with a tampered tile hash rejected | partial: page/bounds/transit tamper `tests/test_native_tiles.py:131`, `:350`; sidecar bound only to the package hash | covered: `tests/test_tile_gates.py:111` |
| 6 | Every unpacked edge allowed for the profile | missing | covered: `tests/test_tile_gates.py:176`, `:207`, native `:230`; Atlanta below |
| 6 | hgv route through the overlay equals monolithic | missing | **open: hgv@1 (other agent)** |
| 7 | Independence: 1-tile cache, unbounded, either order | covered: `tests/test_tiles.py:276`, `tests/test_native_tiles.py:288` | covered; plus workers, `tests/test_tile_gates.py:250` |

### Section 11: parity tests (Atlanta as 16, 64 and 256 tiles)

| ID | Before | After |
|---|---|---|
| P1 build | partial: `check_build_parity` on fixture/grid (`tests/test_tiles.py:142`, `:496`); one Atlanta 64-tile run recorded in `docs/tile-usage.md:118`, no script, no 16/256 | Atlanta 16/64/256 measured (below) |
| P2 search | partial: 60 random seed-52 Atlanta trips on 64 tiles (`benchmarks/native_tiles_atlanta.py`, `native/tiles.md:274`), 80 grid pairs (`tests/test_tiles.py:496`); no strata, no near-cut set | 4 x 1,000 stratified + 1,000 near-cut pairs, 3 cuts (below); harness tested `tests/test_tile_gates.py:361` |
| P3 boundary turns | partial: fixture (`tests/test_tiles.py:169`, `:230`), random grid bans; crossing bans never counted on Atlanta | every crossing ban and ghost restricted entry, counted, 3 cuts (below) |
| P4 snap | partial: 800 Atlanta endpoints (`native/tiles.md:310`), grid (`tests/test_tile_snap.py:82`) | 18,000 random + 2,000 within 10 m of a cut, per cut (below) |
| P5 metrics | partial: f64 relative 1e-9 in the Atlanta benchmark | same, on every P2 pair with an identical path (below). Production f32/f16 columns do not exist: that half stays **open** |
| P6 order | partial: cache size and query order (`tests/test_tiles.py:276`, `tests/test_native_tiles.py:288`); no multi-worker runner | 1 vs 2 workers, cache 0 / 64 MB / 2 GB, tile / random / input order: `tests/test_tile_gates.py:250`, `:264`; Atlanta below |
| P7 profile | missing | **open: owned by the access/profile work** |
| P8 traffic | missing; the builder computes traffic columns on the whole graph (`opennav/tiles/build.py:47`) | `build_tiles(metros=...)`: `tests/test_tile_gates.py:310`, `:326`; Atlanta below |

### Section 12: gates

| Gate | Before | After |
|---|---|---|
| G2 build parity | partial: P1 as above; shuffled rebuild byte-identical on the fixture only (`tests/test_tiles.py:399`) | Atlanta P1 and shuffled-parquet rebuild (below) |
| G3 correctness | partial: fixture car items green; P2/P3/P4 not at design scale | car items as above; P2/P3/P4 measured (below); hgv items open |
| G4 shortcut validity | partial: Rust prototype overlay negatives (`native/tests/handbuilt.rs:138`, `native/src/parity.rs:274`, `:319`); tile sidecar refused only params changes and byte tampering | all negative tests (`tests/test_tile_gates.py:95-173`); unpacked-edge check over 10,000+ Atlanta routes (below) |
| G5 determinism | partial (P6 partial) | measured (below) |

## Atlanta results

RESULTS_PLACEHOLDER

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
python -m benchmarks.tile_gates g2 $G
python -m benchmarks.tile_gates report $G             # gates/report.json
```

Fast offline versions: `python -m pytest -q tests/test_tile_gates.py` (the native variants skip unless the
tiled library is built, as in `native/tiles.md`).
