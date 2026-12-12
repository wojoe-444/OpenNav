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

## Passenger routing on a real `RoadGraph` (#81, opt-in)

`opennav.passenger` runs the passenger pipeline of `opennav.engine` with snapping and
search in Rust, on the same `RoadGraph` and `CostModel` objects the Python engine uses:

```python
from opennav.engine import Engine
from opennav.engine.summary import route_summary
from opennav.providers.opennav_local import OpenNavProvider
from opennav.passenger import native_engine, supports

eng = Engine.load("atlanta")             # local data only, as before
fast = native_engine(eng)                # optional: native_engine(eng, tiles=tile_of_edge)
assert supports("alternatives") and not supports("override_weights")
result = OpenNavProvider().route_points(fast, request, origin, destination)   # full RouteResult
dist_m, eta_s = route_summary(fast, origin, destination, departure)
```

`native_engine(eng)` has the `graph`, `model` and `router` attributes that `route_points` and
`route_summary` read, so the result is the usual `RouteResult` (steps, summary, warnings,
congestion, geometry, alternates). Nothing in `opennav` imports `opennav_native` (a test checks
this in a fresh interpreter), so default behaviour does not change.

| Piece | Where it runs | Oracle it mirrors |
|---|---|---|
| Snapping: k nearest densified vertices, projection, both directions of the piece, highway/ramp exclusion | Rust (`passenger.rs`, `SnapIndex`; grid index instead of `cKDTree`) | `Router.snap` |
| Best path: line graph, exact turn costs, banned turns, start copies, partial first/last edges | Rust (`core::Engine`, the #58/#64 search, optional shortcut overlay) | `Router.search(alternatives=0)` |
| Via-node alternatives: forward and backward full Dijkstra, stretch, share and local-optimality filters | Rust (`PassengerRouter::search`) | `Router.search` |
| Per-traversal times and turn seconds | Rust | `Router.path_times` |
| Traffic and turn **weights** (time-of-day model, params) | Python `CostModel`, passed in as arrays, cached per departure minute | `Router._weights` |
| Guidance text, summary, warnings, congestion, geometry slicing, alternate naming | Python, unchanged code | `OpenNavProvider.route_points` |
| `search(..., override=...)` (map matching, calibration) | not supported: `NotImplementedError` | |

`CAPABILITIES` in `opennav.passenger` holds that table for checks at run time.

### Evidence (offline, synthetic networks, Windows x86-64, Python 3.12, release build)

* `cargo test --offline`: 5 more Rust tests (numpy-compatible sum and interpolation, snapping a
  hand-built square, best path plus one alternative, stretch filter, errors).
* `pytest bindings/tests/test_passenger.py` (13 tests) against the live Python engine. Networks
  are built with `build_graph` from synthetic segments in `tmp_path`: the five fixture networks,
  plus 12x9 jittered city grids with a motorway row, a US-41 primary, one-ways, gated roads and
  4% random banned turns. Traffic changes by edge and hour.
  * Snap parity (edges, fractions, point, distance) for every trip, including `allow_highway` and
    the "no drivable road" case.
  * `search` with 0 and 2 alternatives at three departure times and free flow. Seeds 11 and 23:
    472 identical best paths and alternative sets, 329 alternatives, **0 ties, 0 mismatches**.
    Times and turn seconds match to 1e-12.
  * Full `route_points` output (every step's text, distance and duration, summary, warnings,
    congestion, geometry, labels) is equal for all fixture queries and 15+ city trips with
    alternates. `route_summary` matches to 1e-12.
  * Shortcut tiles give the same best-path cost; NoRoute, empty-snap and override errors.
* `python bindings/bench_passenger.py` (synthetic grid, warm weights, same machine):

  | Graph | snap | best path | 2 alternatives | `route_points` with guidance | parity |
  |---|---:|---:|---:|---:|---|
  | 5,875 edges, 16,185 turns, 100 trips | 2,347 → 50,472 /s (x21) | 1,825 → 6,910 /s (x3.8) | 567 → 1,048 /s (x1.8) | 111 → 158 /s (x1.4) | 100/100 identical |
  | 53,734 edges, 150,569 turns, 60 trips | 2,799 → 51,317 /s (x18) | 190 → 654 /s (x3.4) | 78 → 105 /s (x1.3) | 38 → 41 /s (x1.1) | 60/60 identical |

  Python → native. Setup: `native_engine` 0.02 s / 0.11 s, compared with 1.0 s / 4.0 s to build
  the Python `Router`. With alternatives, the two full Dijkstra searches and the Python guidance
  take most of the time, so the gain there is small.

### Limitations and remaining work for #81

* **Traffic weights and guidance are still Python.** Rust routes on the weights `CostModel`
  produces, and the provider's guidance code builds steps from the Rust paths. Moving the
  time-of-day model and the guidance text into Rust is the remaining part of #81.
* **Not checked on real map data or held-out Google cases.** That needs a built region (a
  download), which this change does not use. Run `bench_passenger.py`'s checks on a region
  graph before relying on it for Atlanta.
* **Snap ties.** The grid index returns the same k nearest vertices as `cKDTree` except when
  distances tie exactly at the k-th place. Ties between equal-cost paths can also resolve
  differently than SciPy. None occurred in the tests above.
* **Memory and #52.** Alternatives run two full searches with dense O(edges) arrays per query,
  like the Python router. Each cached departure minute keeps one weight set (at most 4). This
  does not move the 1 GB / 100,000 trips per hour goal.
* The local-optimality test uses arc costs floored at 1e-6, while Python uses the raw
  turn + edge cost. They differ only on arcs that cost less than a microsecond.
