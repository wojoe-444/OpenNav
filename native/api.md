# OpenNav native router: stable Rust API and CLI (#74)

`native/` builds one std-only crate, `opennav-shortcuts`, with no dependencies. It has two
supported entry points:

* **`opennav_shortcuts::api`**: the Rust interface for other crates (API version 1).
* **`opennav-shortcuts`**: a standalone binary that routes on local network files and prints JSON.

Both run fully offline. They never open a socket, download data, collect telemetry or call a paid
service. The other public modules (`graph`, `overlay`, `search`, `router`, `fixture`, `parity`, ...)
are prototype internals for #58 and the Python bindings, and they may change without notice.

## What it computes

It finds the exact least-cost route on the engine's turn-aware line graph, the same search the Python
`Router.search` runs. It takes the weights the Python cost model produced for one scenario: a profile,
a departure-time key and a set of parameters. Distance and duration are computed from the unpacked
edge path with the oracle's formulas (#55). Optional grid **shortcuts** change how much work a query
does, never the answer. If a shortcut table does not check out, the router falls back to exact search
and says so.

## Network files (format 1)

A network file is plain text, one record per line, in the same format as the parity fixtures:

```text
fixture 1
name NAME
data_version V
nodes K        then K x  node <lat> <lon>
edges E        then E x  edge <tail> <head> <length_m>            (directed; ids are line order)
arcs A         then A x  arc <edge_in> <edge_out>                (allowed turns, sorted by edge_in)
scenario NAME                                                    (one or more blocks)
key <profile> <profile_hash> <time_key> <params_key>
edge_time <E seconds>
arc_cost  <A routing costs: turn cost + edge_time[edge_out]; inf = turn blocked>
arc_real  <A real turn seconds, for reported duration>
query ...      optional regression lines with the Python engine's answers (ignored for routing)
end
```

Network files come from three places, all local:

| Source | Command |
|---|---|
| A graph you built (`RoadGraph.save` pickle) | `python native/tools/export_network.py --graph graph.pkl --free --depart 2026-12-16T08:00 -o region.txt` |
| An Overture-shaped `segments.parquet` | `python native/tools/export_network.py --segments segments.parquet --free -o region.txt` |
| The generated Fernbrook demo town | `python native/tools/export_network.py --fernbrook --depart 2026-12-16T08:00 --sample 60 --seed 74 -o fernbrook.txt` |

The exporter uses the production `CostModel` and `Router`, so the weights are the engine's own. Add
`--sample N` to record N random queries answered by the Python engine. That turns the file into a
regression oracle for `opennav-shortcuts check FILE`. Only load pickles you built yourself, because
loading a pickle can run code. `native/fixtures/networks/fernbrook.txt` is committed and was produced
by the Fernbrook command above. Running it again gives a byte-identical file.

## Rust API

```rust
use opennav_shortcuts::api::{LocalRouter, Network, RouterOptions, Shortcuts, parse_snap};

let net = Network::load("native/fixtures/networks/fernbrook.txt".as_ref())?;      // ErrorKind::Io / Parse
let router = LocalRouter::new(&net, "wed-0800", RouterOptions::new(Shortcuts::Grid { cols: 4, rows: 4 }))?;
let src = net.snap_nearest(0.012, 0.012)?;            // or parse_snap("588:0.44,589:0.56")?
let dst = net.snap_nearest(0.05, 0.07)?;
let r = router.route(&src, &dst)?;                    // ErrorKind::NoRoute when unreachable
println!("{} m, {} s, edges {:?}, {}", r.distance_m, r.duration_s, r.edges, r.to_json());
```

| Item | Contract |
|---|---|
| `API_VERSION`, `NETWORK_FORMAT_VERSION` | Both are `1`. They are bumped on any breaking change to the API, the JSON output or the file format. |
| `Network::load/parse` | Reads format 1 and validates the graph (ranges, sorted arcs, edges that meet at a node, finite values). |
| `Network::{name, data_version, n_nodes, n_edges, n_turns, scenarios, scenario_key, check_snap, snap_nearest}` | Inspection and endpoint helpers. |
| `LocalRouter::new(&Network, scenario, RouterOptions)` | Owns everything it needs, so the `Network` can be dropped. It is `Send + Sync` and can be shared across threads. With shortcuts, it builds and checks the tile tables once. |
| `LocalRouter::{route, route_many}` | `route_many` returns one result per pair. A failed pair never aborts the others. |
| `RouteResult` | `cost, distance_m, duration_s, edges, start_frac, end_frac, method, fallback, shortcuts_used, settled`, plus `to_json()` with keys in that order. |
| `Error { kind(), message(), to_json() }` | `ErrorKind::code()` is stable: `usage`, `io`, `parse`, `invalid_input`, `unknown_scenario`, `no_route`, `internal`. |
| `parse_snap`, `Shortcuts::parse` | Accept the CLI syntaxes `EDGE:FRAC[,EDGE:FRAC]` and `none` / `grid:CxR`. |

Snap fractions must lie in `[0, 1]`. A difference of a few rounding steps (`FRACTION_SLACK`) is
accepted. Larger differences are rejected, never clamped. `ErrorKind`, `Shortcuts`, `RouterOptions`
and `RouteResult` are `#[non_exhaustive]`: build options with `RouterOptions::new`. The crate version
stays `0.0.0` and `publish = false` because the version is pinned in `bindings/Cargo.lock`. The API
contract is versioned by `API_VERSION`, not by the crate version.

## CLI

```powershell
$env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
cargo build --offline --locked --release --manifest-path native/Cargo.toml
$cli = "native/target/release/opennav-shortcuts"
& $cli version
& $cli info  --network native/fixtures/networks/fernbrook.txt
& $cli route --network native/fixtures/networks/fernbrook.txt --from pt:0.012,0.012 --to pt:0.05,0.07 --shortcuts grid:4x4
& $cli batch --network native/fixtures/grid3x2.txt --queries pairs.txt     # or --queries - for stdin
& $cli bench --network native/fixtures/networks/fernbrook.txt --shortcuts grid:2x2 --repeat 50
& $cli check native/fixtures/networks/fernbrook.txt                         # parity matrix vs the oracle
```

* An endpoint is `EDGE:FRAC[,EDGE:FRAC...]` (an engine snap) or `pt:LAT,LON` (nearest edge, see the
  limits below). `--scenario` defaults to the file's first scenario and `--shortcuts` to `none`.
* `version`, `info`, `route` and `bench` print exactly one JSON object on stdout. Success looks like
  `{"ok":true,"api_version":1,...}` and failure like
  `{"ok":false,"api_version":1,"error":{"code":"no_route","message":"..."}}`. Nothing is written to
  stderr.
* `batch` reads lines of `[ID] FROM TO`, skipping blank lines and `#` comments. It writes one JSON
  line per query: `{"id","line","ok","route"|"error"}`. A failing query does not stop the batch.
* Exit status: `0` ok, `2` usage, `3` io/parse, `4` invalid_input/unknown_scenario, `5` no_route
  (for `batch`: some query failed), `70` internal.
* `check` keeps its original text report and exit codes (0 pass, 1 failure).

Example output (Fernbrook, Wednesday 08:00, `grid:4x4`):

```json
{"ok":true,"api_version":1,"network":"fernbrook","scenario":"wed-0800","shortcuts":"grid:4x4",
 "origin":[{"edge":588,"frac":0.44229195692076334},{"edge":589,"frac":0.5577080430792367}],
 "destination":[{"edge":428,"frac":0.35840235105530527},{"edge":429,"frac":0.6415976489446947}],
 "route":{"cost":1332.4657667590018,"distance_m":11686.856050701434,"duration_s":1332.465766759002,
  "edges":[588,590,92,94,640,642,644,646,1196,1188,1190,1201,864,866,868,424,426,428],
  "start_frac":0.44229195692076334,"end_frac":0.35840235105530527,"method":"hierarchical",
  "fallback":null,"shortcuts_used":3,"settled":682}}
```

## Tests and packaging

`cargo test --offline --locked --manifest-path native/Cargo.toml` runs:

* `tests/consumer.rs` uses only `api` to route:
  * every fixture query x 5 scenarios x 4 shortcut settings is compared against the Python oracle
    (cost always, distance and ETA when the paths are identical);
  * the Fernbrook network's 60 engine answers must match path-for-path, with and without shortcuts;
  * plus error classes, thread sharing, a hand-written network, `snap_nearest`, and JSON validity
    and key order.
* `tests/cli.rs` runs the built binary: JSON on stdout for every command and error, the documented
  exit codes, `batch` on stdin, `bench`, and `check`.
* `examples/route.rs` is a minimal consumer, and the doc test in `src/api.rs` is compiled too.
* The existing `tests/parity.rs` and `tests/handbuilt.rs` are unchanged.

Package dry-run: `cargo package --offline --locked --manifest-path native/Cargo.toml` packs the files
in `include` and builds the packaged crate in isolation. Running `cargo test --offline --locked` inside
`native/target/package/opennav-shortcuts-0.0.0/` passes, so the package carries everything its tests
need. It warns that no license is set; the repository has no license
file to point at. Nothing is published.

## Limits

* `pt:LAT,LON` / `snap_nearest` treats each edge as a straight line between its nodes, because
  network files carry no shape points. It ignores road-class and access rules. For results that match
  the Python engine, pass the engine's own snaps (`EDGE:FRAC`), as the exporter's `query` lines do.
* There is no snapping to addresses or place names, no turn-by-turn guidance, no alternatives and no
  geometry output: only the edge path.
* Weights are fixed per scenario. A departure time that has no scenario in the file needs a new export.
  Nothing quantises time or blends between scenarios.
* Network files are text and are loaded whole into memory. They are meant for town or metro scale,
  not national graphs; see the open gates in `README.md` and #52.
* Shortcuts give no speed win at these sizes. On Fernbrook (1,206 edges) they cut settled states by
  about 30% but query time is about the same as exact search, and a finer grid is slower. See the
  numbers in the #74 PR.
