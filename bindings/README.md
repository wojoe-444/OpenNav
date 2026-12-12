# bindings/: in-process Python bindings for the native search (#64)

`opennav_native` is a PyO3 extension that calls the existing `native/` line-graph search
(`opennav-shortcuts`: exact Dijkstra plus the optional shortcut overlay with exact fallback) from
Python in the same process. No subprocess, no ctypes, no files and no network.

* **Separate crate.** `bindings/` depends on `../native` by path. Nothing in `native/` changes:
  it stays std-only and network-free, and its CLI, ctypes kernels, tests and fixtures are
  untouched.
* **Shipped in the `opennav` wheel (#73).** The root package compiles this crate as
  `opennav._native` and exposes it as `opennav.accel`, which has the same API. Users need nothing
  from this directory: `pip install opennav-*.whl` already includes the extension. See
  [docs/packaging.md](../docs/packaging.md) for platforms, air-gapped installs and limitations.
* **Opt-in at runtime.** The default engine, CLI, batch path and viewer never import it, and they
  behave exactly as before.
* **Never published.** Both manifests set `publish = false` / `Private :: Do Not Upload`.

## Standalone build (bindings work only, offline once the crates and maturin are cached)

This builds a separate `opennav_native` distribution. `opennav.accel` uses it only when the
`opennav` install has no bundled extension (for example `OPENNAV_NATIVE=off pip install -e .`).
Never install both into one environment: `.github/check_wheel.py` and `tests/test_accel.py`
reject that.

Needs Rust ≥ 1.85 and CPython ≥ 3.10. The wheel uses the stable ABI (`abi3-py310`), so one build
serves every CPython from 3.10 up on that platform.

```powershell
$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
cd bindings
cargo test --offline                     # pure-Rust core + fixture parity; needs no Python
# into the active virtualenv:
pip install maturin
maturin develop --release --offline
# or build a wheel and install it anywhere:
maturin build --release --offline --out dist
pip install dist/opennav_native-0.1.0-cp310-abi3-*.whl
```

With uv and a warm cache, the same thing runs fully offline:
`uv pip install --offline maturin` and then `maturin build ...` as shown.

Then, from the repository root:

```powershell
python -m pytest -q bindings/tests            # via opennav.accel; skips if no extension is installed
python bindings/bench.py --nx 100 --ny 100 --pairs 500
```

`cargo test` builds without the `python` feature, so it does not link libpython. maturin turns
the feature on (see `pyproject.toml`).

## Use

```python
from opennav.accel import Graph, Router, NoRouteError     # or: from opennav_native import ... (standalone)

g = Graph(node_lat, node_lon, tail, head, length_m, arc_in, arc_out, data_version="atl-2026-11")
r = Router(g, edge_time, arc_cost, arc_real)                # exact search
r_fast = Router(g, edge_time, arc_cost, arc_real, tiles=tile_of_edge)   # + shortcut overlay

route = r.route([(origin_edge, 0.25)], [(dest_edge, 0.8), (dest_twin_edge, 0.2)])
route.cost, route.distance_m, route.duration_s, route.edges, route.method

routes = r.route_many([(src, dst), ...])      # Route or None (unreachable), in input order
```

Data contract. These are the arrays `native/tools/export_fixtures.py` takes from the engine:

| Argument | Meaning |
|---|---|
| `tail`, `head`, `length_m` | One per directed edge (line-graph state). |
| `arc_in`, `arc_out` | Allowed turns, **sorted by `arc_in`**, with `head[arc_in] == tail[arc_out]`. |
| `edge_time` | Seconds to drive each edge (`Router.edge_time`), finite and ≥ 0. |
| `arc_cost` | Routing cost per turn: turn cost + `edge_time[arc_out]` (`Router.arc_w`). `inf` blocks the turn. Clamped to 1e-6 like `Router.search`. |
| `arc_real` | Real turn seconds (`turn_costs(routing=False)`), used for the ETA only. |
| snaps | `[(edge, fraction), ...]`, the engine's snap pieces. Fractions must be in `[0, 1]` with up to `FRACTION_SLACK` (8 ulp) above 1. That is the same allowance as the existing ctypes bridge, and fractions are never clamped. |
| `tiles` | Optional tile id per edge. Any assignment gives exact answers; it only changes speed. |
| `profile`, `profile_hash`, `time_key`, `params_key` | Opaque strings for the weight key. The overlay is validated against them. |

`Route.cost` is what the search minimised (`Path.cost`). `distance_m` and `duration_s` come from
the unpacked edge path with `route_summary`'s formulas, never from shortcut sums.

### Errors and safety

| Situation | Python sees |
|---|---|
| Malformed graph, weights, tiles or snap (lengths, ranges, NaN/inf, unsorted or disconnected arcs, fraction out of range) | `ValueError` (`TypeError`/`OverflowError` if a value cannot become a number or a u32 at all) |
| Destination unreachable | `opennav_native.NoRouteError` (a `LookupError`). `route_many` returns `None` for that pair. |
| Malformed pair inside `route_many` | `ValueError("pair <i>: ...")` |
| Broken internal invariant | `RuntimeError` |
| Rust panic | `pyo3_runtime.PanicException` (unwinding is kept on; the interpreter does not abort) |

Every input is validated in Rust before the search runs, and there is no `unsafe` in this crate.
`Graph`, `Router` and `Route` are immutable. Searches and the overlay build release the GIL, and
one `Router` may be queried from many threads at once (tested). Inputs are copied into Rust once,
so changing the Python lists afterwards has no effect.

## Evidence (offline, this branch)

* `cargo test --offline`: 7 hand-computed core tests (partial edges, detour vs overlay, error
  classes, batch continues past failures, bad construction, path re-costing, `Send + Sync`). One
  more test runs every `native/fixtures/*.txt` scenario and query through `core::Engine`: exact,
  per-edge tiles and by-tail tiles, single calls and batches. All of them must match the Python
  oracle's cost, and distance and ETA too whenever the path is identical.
* `pytest bindings/tests` runs 29 tests through the **real extension module**:
  * Stored-oracle parity for all 5 fixtures. Each runs 5 scenarios with 5 tilings (exact,
    per-edge, halves, scatter, by-tail), as single calls and as `route_many`. Totals: chain 125
    identical; grid3x2 470 identical + 5 counted ties; grid8x6 1,175 identical; loop 75 identical;
    oneway 50 identical + 25 no-route. Every tiled query was answered hierarchically, with 115
    shortcuts unpacked in total.
  * Live parity: `grid3x2`, `loop` and `oneway` are regenerated in-process from the current
    `opennav.engine` (`route_summary`) and routed through the binding. Nothing is written to disk.
  * NumPy inputs, blocked turns, every error class, the fraction slack, concurrent queries
    from 4 threads on one `Router`, and read-only results.
* `bench.py` on a Windows dev host (Python 3.12, release wheel). This is a synthetic jittered grid
  with whole-edge snaps, and every cost is cross-checked against an independent SciPy line-graph
  Dijkstra:

  | Graph | Graph() / Router() / overlay build | exact `route()` | exact `route_many` | overlay `route_many` | SciPy Dijkstra (cost only) |
  |---|---|---:|---:|---:|---:|
  | 39,600 edges, 117,608 arcs, 8x8 tiles | 0.006 / 0.004 / 0.32 s | 387 pairs/s | 389 pairs/s | 394 pairs/s | 207 pairs/s |
  | 358,800 edges, 1,072,808 arcs, 16x16 tiles | 0.066 / 0.034 / 4.9 s | 43 pairs/s | 45 pairs/s | 59 pairs/s | 19 pairs/s |

  Single-call and batch rates are almost the same, so the Python→Rust call overhead is small next
  to the search. The SciPy column runs a full single-source search per pair (`min_only`) and is
  only a sanity baseline, not the production engine. Do not read these figures as #52 throughput.

## Limitations

* **This binds the `native/` prototype search, not the production pipeline.** There is no snapping,
  traffic model, profile evaluation or CSV batch here. The caller supplies the line graph, the
  weights and the snaps, for example from `opennav.engine` as `export_fixtures.py` does. The
  Atlanta ALT kernel (`bounded.rs`, ctypes via `opennav/engine/native.py`) and the `.otile`
  sweeps (`tiled.rs`) stay `pub(crate)` in `native/` and are not exposed. Exposing them would
  need changes in `native/`, which this issue keeps out of scope.
* **Speed is the prototype's.** The exact kernel allocates dense per-query arrays, which costs
  O(edges) per query, and the overlay is rebuilt in memory for every `Router`, with nothing
  stored on disk. The overlay is re-validated once per `route()` call and once per `route_many`
  batch, so prefer `route_many` when you use `tiles`. Nothing here bounds memory. It does not
  advance the #52 1 GB / 100,000 trips per hour goal, and it does not regress it, because the
  default paths never load this module.
* **Ties.** When two paths cost the same, Rust and SciPy may choose different ones. Parity counts
  such a case as a tie only when both paths are legal and re-cost to the optimum. Tolerance is
  relative 1e-9 in f64.
* **Input conversion.** Columns are converted element by element. Pass `.tolist()` for very large
  NumPy arrays; there is no zero-copy buffer path yet. Edge and node ids are u32.
* **Platforms.** The standalone `maturin` build was tested only on Windows x86-64 (#64). The
  bundled build in the `opennav` wheel is built and tested in CI for Linux x86-64/ARM64,
  Windows x64 and macOS Intel/ARM (`.github/workflows/wheels.yml`, docs/packaging.md).
