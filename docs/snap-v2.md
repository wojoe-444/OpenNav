# Snap blocks v2: native exact snapping (WP3)

`snap.bin` v2 replaces the v1 spatial snap blocks written by `prepare_pages(..., snap_index=True)`.
Snapping over v2 runs in Rust (`native/src/snap.rs`). Each snap is one call through `ctypes.CDLL`,
which releases the GIL. The result is bit-for-bit the same as the Python oracle in
`opennav/tiles/snap.py`. The Python oracle stays the reference, and every gate below compares
against it.

## Format

`snap.bin` v2 is a sequence of blocks followed by a binary directory. The index stores the
directory's offset, size and SHA-256 under `snap_blocks_v2`.

* **Block** (header `<8sIIIIQ`: magic `ONSNAPB2`, version, edges, groups, points, payload bytes).
  It holds up to 128 directed edges of one tile, grouped spatially (STR packing). The payload
  holds, in order:
  * the points of each geometry group (f64 lat/lon);
  * the piece id, length and edge key of each edge;
  * the group offsets into points and edges;
  * the local edge id, flags, class and a `reversed` byte.

  A road's two directions share one geometry group: the reverse edge is stored only as a
  descriptor with `reversed = 1`. Edges pair only when their geometry is bitwise reversed or
  identical and their lengths have the same bits.
* **No densified vertices are stored.** The reader densifies each edge on the fly
  (`num::densify`), using the same operations in the same order as `snap.densify`:
  * `np.hypot` segment lengths;
  * a `cumsum` done as a pairwise sum;
  * `np.linspace` positions;
  * `np.interp`, NaN fallback included;
  * CPython float floor division for the vertex count.
* **Directory** (header `<8sIIQ`: magic `ONSNAPD2`). One entry per tile, `<4dQQ32s`: the tile
  extent, the block offset and size, and the SHA-256 of the tile's blocks. Every block is checked
  against its digest when it is read. A mismatch raises `TileIntegrityError` naming SHA-256, and a
  truncated or extended file fails the size check.
* **Version.** v1 sidecars (`snap_blocks_v1`, densified vertices stored) are still read by the
  Python `SnapPages` reader. An older reader looks for the v1 key, does not find it in a v2 index,
  and snaps from raw tiles: still correct, only slower.

## Exactness

Kept exactly, and covered by `tests/test_snap_native.py` and the gates below:

* **Candidate set.** The owners of the 64 nearest densified vertices, with ties at the 64th
  distance ordered by stable edge key; owners dropped at the cutoff become `extra`.
  Admissibility (class above trunk and not a link, unless highways are allowed) is applied
  after selection.
* **Projection.** `_project` has a scalar path for 2-point edges and a vector path otherwise,
  including numpy's `-0.0` clip semantics and the `0.0 + pairwise` order of `ndarray.sum()`.
* **Hysteresis and ties.** The 0.05 m hysteresis walks in snap-order rank order when ranks are
  loaded. Rank lookup uses two phases: Rust returns the owners, Python looks up their ranks, Rust
  resolves. The `tie` flag is computed the same way as in Python, and #116's per-area projection
  latitude is applied.
* **Pruning.** A tile extent or block box is skipped only when its distance lower bound exceeds
  the current 64th distance by a relative 1e-12 plus 1 µm. This is conservative because
  `np.interp` can overshoot an edge's box by an ulp. Eligibility against `r_max` per edge box
  stays exact (`bd <= r_max`), as in Python.
* **FMA.** Rust never contracts. numpy's `interp` can be built with FMA on arm64, so at load the
  library runs densify, projection and box distance on fixed cases in both modes and keeps the
  mode that matches numpy bit for bit. If neither matches, the reader refuses to snap
  (`TileMismatchError`).
* **Memory.** The block LRU is capped at 8 MB (`SNAP_CACHE_MAX_BYTES`). When v2 is loaded the raw
  tile cache is unused, so its budget is moved to pages.

## Gates (measured, Windows release build)

| Gate | Points | Identical | No road (both) | Tie-flagged | Untied differences |
|---|---:|---:|---:|---:|---:|
| P4 Atlanta t16, random | 18,000 | 17,991 | 9 | 0 | **0** |
| P4 Atlanta t16, ≤10 m of a cut | 2,000 | 2,000 | 0 | 0 | **0** |
| P4 Atlanta t64, random | 18,000 | 17,991 | 9 | 0 | **0** |
| P4 Atlanta t64, ≤10 m of a cut | 2,000 | 2,000 | 0 | 0 | **0** |
| P4 Atlanta t256, random | 18,000 | 17,991 | 9 | 0 | **0** |
| P4 Atlanta t256, ≤10 m of a cut | 2,000 | 2,000 | 0 | 0 | **0** |

In every P4 run, all 20,000 v2 snaps were also bit-for-bit equal to the stored v1 native snaps:
same coordinates, distance, keys, fractions and tie flag. The v2 reader used 0.71 ms (t64), 0.72 ms
(t16) and 0.77 ms (t256) of CPU per snap, with an 8 MB block LRU.

The `native-snap` CI job runs `tests/test_snap_native.py` and the snap tests on Linux x86-64,
Windows x86-64 and macOS arm64. They include bitwise densify and projection checks against
numpy and comparisons of v2 against the Python snaps.

Multi-state snap parity (`tile_gates r5ms --pages`, `ms2-pkg` with v2 blocks, no snap-order
sidecar). It compares the v2 reader against the monolithic oracle for each clip, and the
`python_differs` column against the Python `TileRouter` on the same point:

| Clip | Points | Identical | No road (both) | Tie-flagged differences | Untied differences | v2 ≠ Python |
|---|---:|---:|---:|---:|---:|---:|
| Atlanta | 2,600 | 2,549 | 3 | 48 | **0** | **0** |
| Charlotte | 2,600 | 2,546 | 0 | 54 | **0** | **0** |

These are the same counts #116 recorded in docs/tile-gates.md. The tie-flagged differences are
tie-break order with no sidecar to settle it; no difference changed only a fraction.

## Sizes and prepare time (measured)

| Package | Tiles / edges | v1 `snap.bin` | v2 `snap.bin` | Ratio | v1 encode CPU | v2 encode CPU |
|---|---|---:|---:|---:|---:|---:|
| Atlanta t16 | 16 cuts | 223,378,752 B | 69,100,534 B | 3.23× | n/m | 4.53 s |
| Atlanta t64 | 64 / 1,010,903 | 223,707,472 B | 69,548,294 B | 3.22× | 22.30 s | 3.80 s |
| Atlanta t256 | 256 cuts | 224,686,608 B | 70,458,414 B | 3.19× | n/m | 4.88 s |
| Multi-state (`ms2`) | 1,667 / 24,998,416 | 7,100,704,208 B | 1,938,754,696 B | 3.66× | n/m | 109.9 s (185.6 s wall, 3 workers) |
| Multi-state sample (every 20th tile) | 84 / 1,260,065 | 356,217,344 B (blocks) | 96,337,010 B (blocks) | 3.70× | 36.02 s | 4.36 s |

"n/m" means not measured. Encode CPU for Atlanta t64 and for the sample is encode only, in one
process, with nothing written (`snap_v2 encode-time`). The other v2 figures cover the full sidecar
build. On the sample, encoding is 8.3× faster than v1. Scaling the sample to all 1,667 tiles gives
an estimated ~715 CPU-s for v1; the full v2 build measured 110 CPU-s.

**National estimate (not measured):** about 12.3 GB for v2, scaling the multi-state ratio
(1.94 GB per 25.0 M edges) to about 158 M Lower-48 edges. v1 would be about 45 GB at the same ratio.

## Snapping CPU (measured, multi-state, 2,400 trips, 2 snaps per trip)

Thread CPU spent in `router.snap` for both endpoints of the 2,400 `g7a` trips, on `ms2-pkg` with no
snap-order sidecar (Windows, contended host; `time.thread_time` ticks at 15.6 ms there, so only the mean and
total are meaningful):

| Reader | Snap CPU ms/trip (mean) | Total snap CPU | Snap bytes read | LRU budget |
|---|---:|---:|---:|---:|
| v1 blocks, Python (base `da43410`) | 11.84 | 28.42 s | 657.5 MB (0.274 MB/trip) | 18.4 MB |
| v2 blocks, Rust (this change) | 2.40 | 5.77 s | 262.7 MB (0.109 MB/trip) | 8.0 MB |

All 4,800 snaps were bit-for-bit identical between the two: coordinates, distance, keys,
fractions and tie flag. 142 of them were tie-flagged in both runs, because this package has no
snap-order sidecar. The review estimated 0.08 MB/trip of snap reads; the measured value is 0.109.

End to end (`benchmarks/multistate.py native`, same 2,400 trips, same library and host), the mean
CPU per trip fell from 68.87 to 55.57 ms. Routes were identical on all 2,395 routable trips, with
0 path, numeric or snap differences. The other 5 trips returned `no_route` in both runs. Wall time
on this shared host was 571 s before and 416 s after. Peak working set was 389 MB before and
391 MB after.

## Review claims checked

* **"7.1 GB → 1.0–1.4 GB multi-state, 45 GB → 6–9 GB national":** overstated. Measured:
  7.10 → 1.94 GB (3.66×) on the multi-state package and 3.2× on Atlanta; the national estimate is
  about 12 GB. Densified vertices are gone, but the geometry and per-edge descriptors remain.
* **"Convexity guarantees the box covers the densified vertices":** not exact in floating point.
  `np.interp` can land an ulp outside an edge's bounding box, so pruning uses a conservative margin
  (see Exactness).
* **"No FMA":** right for Rust, but numpy itself may use FMA on some arm64 builds. The library
  detects which mode numpy uses at load time instead of assuming.
* **Confirmed in the v1 Python reader:** `cutoff()` (an `np.partition`) ran several times per
  block, tile distances were argsorted over every tile, and each block's digest was formatted
  with `.hex()`. The v2 path does none of this: Rust keeps the extents in memory, prunes by
  extent, and compares raw digests. The v1 Python reader is kept unchanged for old sidecars.

## Reproduce

```sh
python -m benchmarks.snap_v2 sidecar PKG SRC_PAGES DST_PAGES --workers 3
python -m benchmarks.snap_v2 encode-time PKG --every 20
python -m benchmarks.snap_v2 p4 GATE_ROOT DST_PAGES out.json --tiles 64
python -m benchmarks.snap_v2 bench PKG PAGES TRIPS out.json
python -m benchmarks.snap_v2 compare a.json b.json
python -m benchmarks.tile_gates r5ms ROOT --ms-data DATA --ms-pkg PKG --pages DST_PAGES --out r5ms-v2.json
```
