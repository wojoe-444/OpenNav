# native/: turn-aware hierarchical shortcuts (prototype for #58)

> **Using this crate from other code or the command line?** See [api.md](api.md): the stable
> `opennav_shortcuts::api` module and the offline `opennav-shortcuts` CLI (#74). Everything below
> documents the #58 prototype internals.

A small, **dependency-free** (std only) Rust prototype of the shortcut layer in
[`docs/national-tiles.md`](../docs/national-tiles.md) section 7, checked against the Python oracle
from #55 (`opennav.engine.summary.route_summary`). The shortcut prototype is isolated from the
production engine. A separate [opt-in Atlanta batch kernel](metro.md) in the same crate runs on
the real Python graph via a cdylib. No default engine or batch path loads it.

Status of the shortcut layer: **prototype, correctness only.** It makes no speed, memory or national-coverage claim.

## What it does

The search space is the engine's own **line graph**: one state per directed edge, one arc per allowed
turn, arc weight = turn routing cost + time of the edge entered.

| Piece | File | Design ref |
|---|---|---|
| Line graph, weight sets, keys, `Mismatch` | `src/graph.rs` | 5, 7.5 |
| Edge to tile assignments (grid, scatter, per-edge) | `src/partition.rs` | 4.2 |
| Overlay: entry/exit portals, per-tile shortcut tables (cost, real seconds, meters), tile hashes, unpack-with-verify | `src/overlay.rs` | 7.2, 7.5 |
| One query kernel for both modes: start copies, partial first/last edge, clamp, shortcut expansion, unpacking, metrics from the unpacked path | `src/search.rs` | 7.1, 7.6 |
| Router: validates the overlay once, picks shortcuts or exact search, reports which | `src/router.rs` | 7.5 |
| Fixture reader, parity harness, CLI | `src/fixture.rs`, `src/parity.rs`, `src/main.rs` | 10, 11 |

Behaviour worth knowing:

* **Exactness.** Tiles holding the trip's endpoints are searched with original arcs; every other tile
  is crossed through shortcuts `W[entry portal, exit portal]` (shortest in-tile cost, `W[p,p]=0`).
  Correct for *any* edge-to-tile assignment, which is why the tests use scattered and per-edge tiles.
* **Partial traversals.** Start copy with `(1-frac_s)*time`, same-edge direct arc only when the
  target is not behind the origin, target hop `offset-(1-frac_t)*time`, every weight clamped to 1e-6,
  repeated edges (loop fixture) handled as in `Router.search`.
* **Reported numbers come from the unpacked path** with the oracle's formulas, never from shortcut
  sums. Shortcut sums are only used to *verify* the unpack.
* **Invalidation, fail closed.** An overlay carries a key: profile id@version, profile content hash,
  time key (`wd<weekday>-m<minute>` or `free`), params key, data version, schema, plus a hash per tile
  (its edges, their out-arcs, and the arcs entering it).
  * Key mismatch (profile, time, params, data version, schema, topology): no shortcut is touched; the
    query runs the exact full-graph search and says so (`Method::Exact(Fallback::Invalid(..))`).
    `Overlay::check` is the strict API that returns the `Mismatch`.
  * Same key but changed tile data: only the affected tiles are searched locally; the rest keep
    their shortcuts.
  * A table that no longer reproduces when unpacked: the query is re-run exactly
    (`Fallback::Unpack`).
* **Blocked turns** (non-finite arc cost, i.e. a profile that forbids a turn) are never traversed,
  including inside shortcuts.

## Reproducible commands

From the repository root. All offline; nothing is downloaded or installed.

```powershell
# Python side (needs the repo's normal dev deps: numpy, scipy, pyarrow, pytest)
python native/tools/export_fixtures.py --check   # fixtures still equal what the oracle produces
python native/tools/verify_fixtures.py           # independent, engine-free consistency check (stdlib only)
python -m pytest tests/test_summary.py -q        # the #55 oracle itself

# Rust side
$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"   # rustc/cargo are installed but not on PATH here
cargo test --offline --manifest-path native/Cargo.toml
cargo run  --offline --manifest-path native/Cargo.toml -- check      # parity matrix with counts
```

Regenerate fixtures (only if the oracle or the exporter changed): `python native/tools/export_fixtures.py`.

Without a Rust toolchain, `export_fixtures.py --check` and `verify_fixtures.py` still run and prove the
fixtures are a faithful target; the Rust code is then **unbuilt and unverified**, and the Rust gates
below are open.

## Fixtures and what the parity run covers

`native/fixtures/*.txt` are written from the live engine: the `tests/test_summary.py` networks
(`grid3x2`, `loop`, `chain`, `oneway`) and a jittered 8x6 grid with mixed classes, one-ways and gated
roads. Each has 5 scenarios (AM peak, Sunday night, PM peak, free flow, and a second profile with
different `Params`), each with the engine's exact `edge_time`, `arc_w`, real turn seconds, the snaps,
and the oracle's cost, `route_summary` distance and ETA, and edge path. The exporter asserts its own
numbers equal `route_summary` for every traffic query.

For each fixture x 9 partitions x 5 scenarios x every query (last run): exact search and hierarchical
search against the oracle, overlays served to the wrong profile/time/params (all rejected, fallback
matches the oracle), key-only edits, silently tampered tiles, and blocked turns.

| Fixture | Oracle comparisons | vs exact on modified data | Identical path | Equal-cost tie | No route | Shortcuts unpacked |
|---|---:|---:|---:|---:|---:|---:|
| chain | 1,530 | 180 | 1,701 | 0 | 9 | 0 |
| grid3x2 | 5,814 | 684 | 6,444 | 54 | 0 | 45 |
| grid8x6 | 14,382 | 1,692 | 16,065 | 0 | 9 | 323 |
| loop | 918 | 108 | 1,017 | 0 | 9 | 5 |
| oneway | 918 | 108 | 684 | 0 | 342 | 0 |

Read these honestly:

* **Ties.** When two paths cost the same, scipy and Rust may pick different ones. Those 54 cases
  (all `grid3x2`) are accepted only as counted ties: both paths are legal and re-cost to the optimum.
  Distance/ETA are compared strictly only when the paths are identical.
* `chain` and `oneway` are too small to need a shortcut (the endpoint tiles cover the whole graph), so
  they test partial traversals, one-ways and unreachable pairs, not shortcuts. Shortcuts are exercised
  by `grid3x2`, `grid8x6`, `loop` and the hand-built tests.
* Fixture "no route" counts mix oracle no-route answers and blocked-turn checks.
* Comparison tolerance is relative 1e-9 (f64 throughout), not the production f32/f16 tolerances.

`cargo test` also has hand-computed cases (`tests/handbuilt.rs`): partial first/last edge arithmetic,
same-edge direct arc, weight clamp, a blocked turn inside a shortcut, every key field failing closed, a
corrupted table caught at unpack, stale-tile detection, deterministic rebuilds.

Verification of the verifier: 13 deliberate bugs were injected, one at a time, into a scratch copy
(wrong table cost, stale tiles ignored or never detected, cut arcs dropped, same-edge arc disabled or
unconditional, clamp removed, unpack verification removed, tile hash weakened twice, key field
ignored, unpack order reversed, blocked arcs followed). `cargo test` caught 12. The survivor is an
equivalent mutant: a `finite` check in the tile-local search that is redundant because
`inf < inf` is already false. Three real gaps this exposed (stale-tile handling masked by the unpack
check, no same-edge / clamp / corrupt-table / entry-portal-hash tests) were fixed before the final run.

## Gates still open (nothing below is claimed)

From `docs/national-tiles.md` section 12. This prototype contributes evidence only to G3/G4-style
logic on synthetic graphs.

| Gate | Status |
|---|---|
| G0 baseline, G6 memory (cgroup v2), G9 national run | not started; needs a Linux host. No `Ledger`/`CgroupMeter` here |
| G1 rule preservation (`car@1` evaluator, `hgv@1`) | not started; there is no second *access* profile in Python to be an oracle. "Profile" here means a different weight set and key; blocked turns are synthetic |
| G2 build parity / stable keys | not started; ids are positional (`seg_idx`), no `edge_key` |
| G3 correctness on real data (Atlanta, 16/64/256 tiles, P1-P8) | not started; only the synthetic fixtures above, with a hand-chosen tile cut rather than Morton ranges |
| G4 shortcut validity at scale | partially evidenced (negative tests above); no 10,000-route unpack audit |
| G7a speed / G7b overlay bytes and build hours | not measured. The kernel allocates dense per-query arrays, tile tables are in-memory `Vec`s, and the hash is FNV-1a (not SHA-256). Do not extrapolate from this crate |
| G8 I/O | not started; no on-disk tile format |
| Time keys | one overlay per (profile, time key, params); no quantisation to a stored key set (design 7.3, R2), so an off-key departure just falls back to exact search |
| Snapping, boundary snapping, guidance | out of scope: snaps come from the Python engine through the fixture |
| Turn-ban parity | arcs are taken as given from the engine, so bans are honoured structurally, but no fixture has `prohibited_transitions` (design R12: none pinned in Python either) |
| Two-level / skeleton overlay | one overlay level only; level 2 is the next step if G7 needs it |
| Packaging decision (R10) | unchanged: this crate is not wired into Python, `pyproject.toml` or CI |

Environment note: Rust 1.99.0 (`stable-x86_64-pc-windows-gnu`) was already installed under
`~/.cargo/bin` (not on PATH); it built and linked with no extra installs. `cargo clippy` is clean.
`cargo` writes `native/Cargo.lock` and `native/target/` (ignored via `native/.gitignore`).
For opt-in exact Rust sweeps over actual disk-backed `.otile` packages, see [tiles.md](tiles.md).
